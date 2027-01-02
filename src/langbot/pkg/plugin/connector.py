# For connect to plugin runtime.
from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import copy
import dataclasses
import datetime
import hashlib
import json
import math
import time
import uuid
import weakref
from typing import Any
import typing
import os
import sys
import httpx
import sqlalchemy
from urllib.parse import urljoin, urlparse
from langbot_plugin.api.entities.builtin.pipeline.query import provider_session
from langbot_plugin.runtime.io.connections.stdio import StdioConnection

from ..core import app
from ..telemetry import usage
from . import handler
from . import runtime_ops
from .dashboard_media import DashboardMedia
from langbot import __version__
from .compatibility import compatibility, incompatible_package, compatible_release
from .errors import (
    PluginConfigConflict,
    PluginRuntimeNotConnectedError,
    PluginInstallationFailedError,
    PluginNotInstalledError,
    PluginTombstonedError,
    MarketplacePluginVersionNotFoundError,
)
from .archive import inspect_plugin_archive_metadata
from .config_coercion import coerce_plugin_config
from .certification import (
    AdmissionDisposition,
    PluginCertificationFacts,
    VerifiedArchiveCertificate,
    decide_plugin_admission,
    execution_mode_for_persisted_installation,
    verify_plugin_archive_certificate,
)
from .github import (
    validate_github_plugin_install_info,
    validate_github_release_asset_url,
)
from ..persistence.repositories.plugin_settings import workspace_settings
from ..utils import bounded_executor, constants, httpclient, platform
from ..utils.managed_runtime import ManagedRuntimeConnector
from langbot_plugin.runtime.io.controllers.stdio import (
    client as stdio_client_controller,
)
from langbot_plugin.runtime.io.controllers.ws import client as ws_client_controller
from langbot_plugin.api.entities import events
from langbot_plugin.api.entities import context
import langbot_plugin.runtime.io.connection as base_connection
from langbot_plugin.api.definition.components.manifest import ComponentManifest
from langbot_plugin.api.entities.builtin.command import (
    context as command_context,
    errors as command_errors,
)
from langbot_plugin.runtime.plugin.mgr import PluginInstallSource
from langbot_plugin.runtime.io.handler import SHARED_WORKER_FILE_STORAGE_DIR
from langbot_plugin.runtime.security import (
    PLUGIN_FILE_STORAGE_DIR_ENV,
    PLUGIN_RUNTIME_CONTROL_TOKEN_ENV,
    PLUGIN_RUNTIME_CONTROL_TOKEN_HEADER,
    validate_runtime_secret,
)
from langbot_plugin.entities.io.context import (
    InstallationBinding,
    PluginExecutionMode,
    PluginInstallationDesiredState,
    PluginWorkerPolicy,
    RuntimeIdentity,
)
from langbot_plugin.entities.io.actions.enums import LangBotToRuntimeAction
from ..core import taskmgr
from ..entity.persistence import bstorage as persistence_bstorage
from ..entity.persistence import plugin as persistence_plugin
from ..api.http.context import ExecutionContext
from ..api.http.service.tenant import TenantContext, require_workspace_uuid
from .webhook_ingress import (
    WEBHOOK_NAME_PATTERN,
    WebhookDeliveryTracker,
    webhook_error_status,
    webhook_request_preview,
)
from ..workspace.errors import WorkspaceError, WorkspaceNotFoundError


_PLUGIN_ARTIFACT_OWNER_TYPE = 'plugin_artifact'
_PLUGIN_ARTIFACT_KEY = 'package.lbpkg'
_PLUGIN_ARTIFACT_STORAGE_MARKER = 'tenant_binary_storage_v1'
_GITHUB_PLUGIN_DOWNLOAD_MAX_BYTES = 10 * 1024 * 1024
_MARKETPLACE_METADATA_MAX_BYTES = 1024 * 1024
# Workspaces read concurrently during a shared reconcile replay. Reads are
# mostly Python-bound, so a small value gets the I/O overlap without
# starving the shared connection pool during boot.
_RECONCILE_WORKSPACE_READ_CONCURRENCY = 4
_MARKETPLACE_PLUGIN_DOWNLOAD_MAX_BYTES = 64 * 1024 * 1024
_MARKETPLACE_SKILL_DOWNLOAD_MAX_BYTES = 10 * 1024 * 1024
_GITHUB_PLUGIN_DOWNLOAD_MAX_REDIRECTS = 5
_GITHUB_ASSET_HOSTS = frozenset(
    {
        'api.github.com',
        'github.com',
        'objects.githubusercontent.com',
        'release-assets.githubusercontent.com',
    }
)
_HTTP_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_CONNECT_TIMEOUT_SECONDS = 180.0
_MANAGED_RUNTIME_SHUTDOWN_SECONDS = 2.0
_HEARTBEAT_INTERVAL_SEC = 20.0
_HEARTBEAT_FAILURE_THRESHOLD = 3
_RECONNECT_MAX_DELAY_SEC = 60.0
_RECONNECT_REQUEST_WAIT_SECONDS = 30.0


# Inline media an event payload may carry. The rest of the Runtime frame
# (MAX_MESSAGE_BYTES) is headroom for the event's other fields.
_EVENT_INLINE_MEDIA_BUDGET_BYTES = base_connection.MAX_MESSAGE_BYTES - 4 * 1024 * 1024
_INLINE_MEDIA_KEYS = ('base64', 'file_base64')


@dataclasses.dataclass(frozen=True)
class _PluginInstallationSnapshot:
    """The durable installation state needed to recover a failed upgrade."""

    installation_uuid: str
    runtime_revision: int
    artifact_digest: str
    install_source: str
    install_info: dict[str, Any]
    enabled: bool
    permission_declaration: Any
    permission_grants: Any
    permission_snapshot: Any
    previous_was_durable: bool

    def __eq__(self, other: object) -> bool:
        # Keep the old helper's digest-like return value compatible for callers
        # that only used the second tuple item for artifact cleanup.
        if isinstance(other, str):
            return self.artifact_digest == other
        if not isinstance(other, _PluginInstallationSnapshot):
            return NotImplemented
        return dataclasses.astuple(self) == dataclasses.astuple(other)


def _iter_inline_media(payload: Any) -> typing.Iterator[tuple[dict, str]]:
    stack = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _INLINE_MEDIA_KEYS and isinstance(value, str):
                    yield node, key
                elif isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(item for item in node if isinstance(item, (dict, list)))


def _inline_media_fingerprint(node: dict, key: str) -> str:
    return json.dumps({k: v for k, v in node.items() if k != key}, sort_keys=True, default=str)


def _shed_oversized_inline_media(
    payload: Any, budget: int = _EVENT_INLINE_MEDIA_BUDGET_BYTES, *, deferred=None
) -> dict[tuple[str, str], list[str]]:
    """Clear inline media from an event payload that would not fit one Runtime frame.

    Message events carry the platform chain twice (``message_chain`` and
    ``message_event.message_chain``), so a single ~6 MiB file already exceeds
    the Runtime's 16 MiB frame and used to fail the whole message. Largest
    payloads are cleared first until the rest fits; components keep their
    url/name/size so plugins can still tell what was sent.

    Deferred Host uploads share this budget. Remove their IDs from the
    per-dispatch admission map before any content is fetched.
    Returns the cleared payloads, in payload order, keyed by component
    fingerprint so ``_restore_inline_media`` can put them back on the returned
    event. Components that look alike but carry different bytes (two photos with
    no id or url) stay separate entries.
    """
    # A deferred dashboard file participates before reading bytes. Each
    # serialized view costs space, even when it points to the same upload.
    deferred = {} if deferred is None else deferred
    groups = {}
    sizes = {}
    total = 0
    for position, (node, key) in enumerate(_iter_inline_media(payload)):
        value = deferred.get(id(node)) if key == 'base64' else None
        if value is None:
            value = node[key]
            if not value:
                continue
            size = len(value)
        else:
            size = len(f'data:{value.mime_type};base64,') + 4 * ((value.size + 2) // 3)
        group = key, _inline_media_fingerprint(node, key), value
        groups.setdefault(group, []).append((position, node))
        sizes[group] = sizes.get(group, 0) + size
        total += size

    shed = []
    for group in sorted(groups, key=sizes.get, reverse=True):
        if total <= budget:
            break
        total -= sizes[group]
        key, fingerprint, value = group
        for position, node in groups[group]:
            if key == 'base64' and deferred.pop(id(node), None) is not None:
                # Dashboard grants use a separate exact position check.
                # Preserve an empty slot in the ordinary byte restore queue.
                value = ''
            shed.append((position, (key, fingerprint), value))
            node[key] = ''
    cleared: dict[tuple[str, str], list[str]] = {}
    for _, group_key, value in sorted(shed, key=lambda entry: entry[0]):
        cleared.setdefault(group_key, []).append(value)
    return cleared


def _restore_inline_media(payload: Any, cleared: dict[tuple[str, str], list[str]]) -> None:
    """Refill media the Host cleared before dispatch; plugins never saw those bytes."""
    pending = {group_key: list(values) for group_key, values in cleared.items()}
    for node, key in list(_iter_inline_media(payload)):
        if not node[key]:
            values = pending.get((key, _inline_media_fingerprint(node, key)))
            if values:
                node[key] = values.pop(0) if len(values) > 1 else values[0]


def _utc_now_iso() -> str:
    """Return the current UTC time as a second-precision RFC 3339 string."""

    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


async def _read_httpx_response_limited(
    response: httpx.Response,
    *,
    max_bytes: int,
    task_context: taskmgr.TaskContext | None = None,
) -> bytes:
    content_length = response.headers.get('content-length')
    declared_size: int | None = None
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError:
            declared_size = None
        if declared_size is not None and declared_size > max_bytes:
            raise ValueError(f'Remote response exceeds the {max_bytes}-byte limit')

    started = time.monotonic()
    if task_context is not None:
        task_context.metadata.update(download_current=0, download_total=max(declared_size or 0, 0))
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
        body.extend(chunk)
        if task_context is not None:
            task_context.metadata.update(
                download_current=len(body), download_speed=len(body) / max(time.monotonic() - started, 0.001)
            )
        if len(body) > max_bytes:
            raise ValueError(f'Remote response exceeds the {max_bytes}-byte limit')
    return bytes(body)


async def _marketplace_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    allow_not_found: bool = False,
    task_context: taskmgr.TaskContext | None = None,
) -> tuple[int, bytes]:
    async with client.stream('GET', httpx.URL(url).copy_merge_params({'langbot_version': __version__})) as response:
        if allow_not_found and response.status_code == 404:
            return response.status_code, b''
        if response.is_error:
            body = await _read_httpx_response_limited(response, max_bytes=min(max_bytes, 64 * 1024))
            try:
                payload = json.loads(body)
            except (ValueError, UnicodeDecodeError):
                payload = {}
            # Space currently returns HTTP 500 for a missing plugin release.
            if isinstance(payload, dict) and str(payload.get('msg', '')).startswith('plugin version not found:'):
                raise MarketplacePluginVersionNotFoundError('The requested plugin version is not available')
        response.raise_for_status()
        return response.status_code, await _read_httpx_response_limited(
            response,
            max_bytes=max_bytes,
            task_context=task_context,
        )


def _decode_json_object(body: bytes, *, subject: str) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f'{subject} returned invalid JSON') from exc
    if not isinstance(payload, dict):
        raise ValueError(f'{subject} returned a non-object response')
    return payload


def _select_marketplace_plugin_version(
    versions: Any,
    *,
    requested_version: str | None,
    plugin_author: str,
    plugin_name: str,
    detail: dict | None = None,
) -> str:
    if requested_version is None and detail is not None and 'compatible_version' in detail:
        return compatible_release(detail)
    if not isinstance(versions, list) or not versions:
        raise ValueError(f'Plugin {plugin_author}/{plugin_name} has no versions')

    if requested_version is None:
        candidate = versions[0]
        if not isinstance(candidate, dict) or not candidate.get('version'):
            raise ValueError(f'Plugin {plugin_author}/{plugin_name} has no versions')
        return str(candidate['version'])

    for candidate in versions:
        if isinstance(candidate, dict) and str(candidate.get('version') or '') == requested_version:
            return requested_version
    raise ValueError(
        f'Plugin {plugin_author}/{plugin_name} version {requested_version} is not available in marketplace'
    )


class _WorkspaceSyncCache(dict[tuple[str, str, int, str, int], tuple[int, list[persistence_plugin.PluginSetting]]]):
    """A child task may reuse a cache hit, but must own its writes."""

    def __init__(self, owner: asyncio.Task):
        super().__init__()
        self.owner = weakref.ref(owner)
        # Completed tasks retain their Context for inspection. Keep the callback
        # itself out of the request context and release its settings on completion.
        owner.add_done_callback(self._release, context=contextvars.Context())

    def _release(self, _task: asyncio.Task) -> None:
        self.clear()


class PluginRuntimeConnector(ManagedRuntimeConnector):
    """Plugin runtime connector"""

    handler: handler.RuntimeConnectionHandler

    handler_task: asyncio.Task

    heartbeat_task: asyncio.Task | None = None

    stdio_client_controller: stdio_client_controller.StdioClientController

    ctrl: stdio_client_controller.StdioClientController | ws_client_controller.WebSocketClientController

    runtime_disconnect_callback: typing.Callable[
        [PluginRuntimeConnector], typing.Coroutine[typing.Any, typing.Any, None]
    ]

    is_enable_plugin: bool = True
    """Mark if the plugin system is enabled"""

    def __init__(
        self,
        ap: app.Application,
        runtime_disconnect_callback: typing.Callable[
            [PluginRuntimeConnector], typing.Coroutine[typing.Any, typing.Any, None]
        ],
    ):
        super().__init__(ap)
        self.runtime_disconnect_callback = runtime_disconnect_callback
        self.is_enable_plugin = self.ap.instance_config.data.get('plugin', {}).get('enable', True)
        self.runtime_profile: typing.Literal['oss_dev', 'shared'] = (
            'shared' if getattr(getattr(ap, 'deployment', None), 'mode', 'oss') == 'cloud' else 'oss_dev'
        )
        self._align_plugin_file_transfer_root()
        self.runtime_identity: RuntimeIdentity | None = None
        self._runtime_id = self._build_runtime_id()
        self.worker_policy: PluginWorkerPolicy | None = None
        self._execution_context: contextvars.ContextVar[ExecutionContext | None] = contextvars.ContextVar(
            f'{self.__class__.__name__}_{id(self)}_execution_context',
            default=None,
        )
        self._known_desired_states: dict[str, PluginInstallationDesiredState] = {}
        self.webhook_deliveries = WebhookDeliveryTracker()
        self._workspace_installations: dict[str, set[str]] = {}
        self._installation_failures: dict[str, dict[str, str]] = {}
        self._workspace_sync_revision = 0
        self._workspace_sync_cache: contextvars.ContextVar[_WorkspaceSyncCache | None] = contextvars.ContextVar(
            f'{self.__class__.__name__}_{id(self)}_workspace_sync_cache',
            default=None,
        )
        self._state_lock = asyncio.Lock()
        self._control_token = str(os.environ.get(PLUGIN_RUNTIME_CONTROL_TOKEN_ENV) or '').strip()
        self._transport_task: asyncio.Task | None = None
        self._reconnect_task: asyncio.Task | None = None
        self._generation = 0
        self._connected = asyncio.Event()
        self.runtime_ops_reporter = runtime_ops.RuntimeOpsReporter(ap)
        self._reconcile_summary: dict[str, Any] = {
            'last_started_at': None,
            'last_duration_ms': None,
            'last_ok': None,
            'failed_installations': 0,
            'missing_artifacts': 0,
        }

    def installation_count(self, workspace_uuid: str) -> int:
        """Count projected installations, including disabled plugins, without a Runtime call."""
        return len(self._workspace_installations.get(workspace_uuid, ()))

    def _invalidate_workspace_caches(self, workspace_uuid: str | None = None) -> None:
        """Invalidate request-local synchronization observations."""

        self._workspace_sync_revision += 1
        cache = self._workspace_sync_cache.get()
        if cache is not None:
            cache.clear()

    @staticmethod
    def _workspace_sync_cache_key(execution_context: ExecutionContext) -> tuple[str, str, int, str, int] | None:
        query_uuid = getattr(execution_context, 'query_uuid', None)
        if not query_uuid:
            return None
        return (
            execution_context.instance_uuid,
            execution_context.workspace_uuid,
            execution_context.placement_generation,
            query_uuid,
            execution_context.entitlement_revision,
        )

    def _cached_workspace_settings(
        self,
        execution_context: ExecutionContext,
    ) -> list[persistence_plugin.PluginSetting] | None:
        key = self._workspace_sync_cache_key(execution_context)
        cache = self._workspace_sync_cache.get()
        if key is None or cache is None:
            return None
        entry = cache.get(key)
        if entry is None or entry[0] != self._workspace_sync_revision:
            return None
        settings = entry[1]
        runtime_settings = [setting for setting in settings if not getattr(setting, 'tombstoned_at', None)]
        desired_ids = {setting.installation_uuid for setting in runtime_settings}
        workspace_ids = self._workspace_installations.get(execution_context.workspace_uuid, set())
        if desired_ids != workspace_ids:
            return None
        known_ids = {
            installation_uuid
            for installation_uuid, desired in self._known_desired_states.items()
            if desired.binding.workspace_uuid == execution_context.workspace_uuid
        }
        if desired_ids != known_ids:
            return None
        for setting in runtime_settings:
            if self._matching_runtime_binding(execution_context, setting) is None:
                return None
        return settings

    def _matching_runtime_binding(
        self, execution: ExecutionContext, setting: persistence_plugin.PluginSetting
    ) -> InstallationBinding | None:
        desired = self._known_desired_states.get(setting.installation_uuid)
        if (
            desired is None
            or setting.installation_uuid in self._installation_failures
            or desired.enabled != setting.enabled
            or desired.binding != self._binding_from_setting(execution, setting)
            or desired.execution_mode != self._execution_mode_from_setting(setting)
        ):
            return None
        return desired.binding

    def _cache_workspace_settings(
        self,
        execution_context: ExecutionContext,
        settings: list[persistence_plugin.PluginSetting] | None,
    ) -> None:
        key = self._workspace_sync_cache_key(execution_context)
        if key is None or settings is None:
            return
        task = asyncio.current_task()
        if task is None:
            return
        cache = self._workspace_sync_cache.get()
        if cache is None or cache.owner() is not task:
            cache = _WorkspaceSyncCache(task)
            self._workspace_sync_cache.set(cache)
        cache.clear()
        cache[key] = (self._workspace_sync_revision, settings)

    def _align_plugin_file_transfer_root(self) -> None:
        """Use the Runtime's plugin file-transfer root when running shared.

        The SDK binds its transfer root to one directory inode with mode 0700 and
        picks the default per process: a shared worker uses
        ``SHARED_WORKER_FILE_STORAGE_DIR``, every other process falls back to
        ``data/temp/lbp``. A host talking to a shared Runtime must use the same root,
        otherwise plugin icons and assets die with "Invalid file transfer
        capability" (the icon route then answers 500/404 instead of the image).
        An explicit operator value always wins.
        """

        if self.runtime_profile != 'shared':
            return
        if os.environ.get(PLUGIN_FILE_STORAGE_DIR_ENV):
            return
        os.environ[PLUGIN_FILE_STORAGE_DIR_ENV] = SHARED_WORKER_FILE_STORAGE_DIR

    @staticmethod
    def _build_runtime_id() -> str:
        """Return the durable identity of this instance's shared Runtime."""

        return f'{constants.instance_id}:plugin-runtime'

    @staticmethod
    def _runtime_connect_timeout(plugin_config: dict[str, Any]) -> float:
        value = plugin_config.get('connect_timeout_seconds', _DEFAULT_CONNECT_TIMEOUT_SECONDS)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError('plugin.connect_timeout_seconds must be a positive number')
        return float(value)

    @staticmethod
    def _runtime_connect_timeout_error(timeout_seconds: float) -> str:
        return f'Plugin runtime did not become ready within {timeout_seconds:g} seconds'

    def _runtime_handler(self) -> handler.RuntimeConnectionHandler:
        runtime_handler = getattr(self, 'handler', None)
        if runtime_handler is None:
            raise PluginRuntimeNotConnectedError('Plugin runtime is not connected')
        return runtime_handler

    @property
    def runtime_online(self) -> bool:
        """Whether optional discovery can consult the Plugin Runtime without waiting for reconnect."""
        return self.is_enable_plugin and self._runtime_available()

    def _runtime_available(self) -> bool:
        runtime_handler = getattr(self, 'handler', None)
        if runtime_handler is None:
            return False
        # Unit-level and explicitly injected handlers do not own a transport.
        # A managed transport must also have completed its handshake.
        return self._transport_task is None or self._connected.is_set()

    async def trigger_scheduled_task(
        self,
        binding: InstallationBinding,
        *,
        task_uuid: str,
        run_uuid: str,
        occurrence_key: str,
        handler_key: str,
        payload: dict[str, Any],
        trigger_source: str,
        scheduled_for: Any,
        attempt: int,
        timeout: float,
    ) -> dict[str, Any]:
        """Dispatch a Core-owned scheduled callback under one installation binding."""
        if not self._runtime_available():
            raise PluginRuntimeNotConnectedError('Plugin runtime is not connected')
        runtime_handler = self._runtime_handler()
        data = {
            'task_uuid': task_uuid,
            'run_uuid': run_uuid,
            'occurrence_key': occurrence_key,
            'handler_key': handler_key,
            'payload': payload,
            'trigger_source': trigger_source,
            'scheduled_for': scheduled_for.isoformat() if hasattr(scheduled_for, 'isoformat') else scheduled_for,
            'attempt': attempt,
        }
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.call_action(
                LangBotToRuntimeAction.TRIGGER_SCHEDULED_TASK,
                data,
                timeout=timeout,
                action_context=binding,
                cancel_peer_on_cancel=True,
            )

    async def get_installation_binding(self, workspace_uuid: str, installation_uuid: str):
        """Return the current binding for a scheduled plugin installation."""
        state = self._known_desired_states.get(installation_uuid)
        if state is not None:
            binding = state.binding
            return binding if binding.workspace_uuid == workspace_uuid else None
        try:
            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_plugin.PluginSetting).where(
                    persistence_plugin.PluginSetting.workspace_uuid == workspace_uuid,
                    persistence_plugin.PluginSetting.installation_uuid == installation_uuid,
                    persistence_plugin.PluginSetting.tombstoned_at.is_(None),
                )
            )
            setting = result.scalar_one_or_none()
            if setting is None or persistence_plugin.is_retired_parser(setting):
                return None
            execution = await self.ap.workspace_service.get_execution_binding(workspace_uuid)
            binding = self._binding_from_setting(execution, setting)
            if getattr(self, 'handler', None) is not None:
                self.handler.register_installation_binding(
                    binding,
                    plugin_author=setting.plugin_author,
                    plugin_name=setting.plugin_name,
                )
            return binding
        except Exception:
            return None

    def _load_worker_policy(self) -> PluginWorkerPolicy:
        """Validate the instance policy without consulting plugin manifests."""

        worker = self.ap.instance_config.data.get('plugin', {}).get('worker')
        if not isinstance(worker, dict):
            raise ValueError('plugin.worker must be configured')
        policy_data = {
            'max_cpus': worker.get('max_cpus'),
            'max_memory_mb': worker.get('max_memory_mb'),
            'max_pids': worker.get('max_pids'),
            'max_open_files': worker.get('max_open_files'),
            'max_file_size_mb': worker.get('max_file_size_mb'),
            'require_hard_limits': worker.get('require_hard_limits', False),
        }
        for field_name in (
            'max_workers',
            'max_total_cpus',
            'max_total_memory_mb',
            'max_installations',
            'max_concurrent_restarts',
            'restart_failure_threshold',
            'restart_failure_window_seconds',
            'restart_circuit_open_seconds',
        ):
            if field_name in PluginWorkerPolicy.model_fields and field_name in worker:
                policy_data[field_name] = worker.get(field_name)
        if self.runtime_profile == 'shared':
            for mode in ('dedicated', 'shared'):
                overrides = worker.get(mode)
                if isinstance(overrides, dict):
                    overrides = dict(overrides)
                    for name, value in overrides.items():
                        # Optional leaves start as null, so env loading preserves
                        # strings. Parse only these trusted numeric config fields.
                        if isinstance(value, str) and name in (
                            'max_cpus',
                            'max_memory_mb',
                            'max_pids',
                            'max_open_files',
                            'max_file_size_mb',
                        ):
                            overrides[name] = float(value) if name == 'max_cpus' else int(value)
                if overrides is not None:
                    policy_data[mode] = overrides
        return PluginWorkerPolicy.model_validate(policy_data)

    def _control_headers(self) -> dict[str, str]:
        """Return the control-channel headers for an external WebSocket Runtime."""
        if not self._control_token:
            if self.runtime_profile == 'shared':
                raise PluginRuntimeNotConnectedError(
                    f'{PLUGIN_RUNTIME_CONTROL_TOKEN_ENV} must be configured with a strong shared secret '
                    'for a Cloud Plugin Runtime'
                )
            return {}
        try:
            self._control_token = validate_runtime_secret(
                self._control_token,
                name=PLUGIN_RUNTIME_CONTROL_TOKEN_ENV,
            )
        except ValueError as exc:
            raise PluginRuntimeNotConnectedError(
                f'{PLUGIN_RUNTIME_CONTROL_TOKEN_ENV} must be configured with a strong shared secret '
                'for an external Plugin Runtime'
            ) from exc
        return {PLUGIN_RUNTIME_CONTROL_TOKEN_HEADER: self._control_token}

    @staticmethod
    def _execution_from_binding(binding: Any) -> ExecutionContext:
        return ExecutionContext(
            instance_uuid=str(binding.instance_uuid),
            workspace_uuid=str(binding.workspace_uuid),
            placement_generation=int(binding.placement_generation),
        )

    @staticmethod
    def _binding_from_setting(
        execution_context: ExecutionContext,
        setting: persistence_plugin.PluginSetting,
    ) -> InstallationBinding:
        return InstallationBinding(
            instance_uuid=execution_context.instance_uuid,
            workspace_uuid=execution_context.workspace_uuid,
            placement_generation=execution_context.placement_generation,
            installation_uuid=setting.installation_uuid,
            runtime_revision=setting.runtime_revision,
            artifact_digest=setting.artifact_digest,
        )

    def _execution_mode_from_setting(self, setting: persistence_plugin.PluginSetting) -> PluginExecutionMode:
        if getattr(getattr(self.ap, 'deployment', None), 'mode', 'oss') != 'cloud':
            return PluginExecutionMode.DEDICATED
        return execution_mode_for_persisted_installation(
            artifact_digest=setting.artifact_digest,
            install_info=setting.install_info,
        )

    def _startup_timeout_for_execution_mode(self, execution_mode: PluginExecutionMode) -> float:
        if execution_mode is not PluginExecutionMode.SHARED_CERTIFIED:
            return 30.0
        worker_policy = self.worker_policy or PluginWorkerPolicy(
            max_cpus=1.0,
            max_memory_mb=512,
            max_pids=64,
            max_open_files=1024,
            max_file_size_mb=128,
        )
        return (
            120.0
            * (
                math.ceil(worker_policy.max_workers / worker_policy.max_concurrent_restarts)
                + worker_policy.max_installations
            )
            + 5.0
        )

    def _legacy_oss_bridge_binding(self, execution_context: ExecutionContext) -> InstallationBinding:
        seed = f'langbot:oss-plugin-bridge:{execution_context.instance_uuid}:{execution_context.workspace_uuid}'
        return InstallationBinding(
            instance_uuid=execution_context.instance_uuid,
            workspace_uuid=execution_context.workspace_uuid,
            placement_generation=execution_context.placement_generation,
            installation_uuid=str(uuid.uuid5(uuid.NAMESPACE_URL, seed)),
            runtime_revision=1,
            artifact_digest=hashlib.sha256(seed.encode()).hexdigest(),
        )

    @staticmethod
    def _artifact_unique_key(execution_context: ExecutionContext, artifact_digest: str) -> str:
        # StorageMgr imports the Application graph that wires this connector;
        # keep the dependency lazy so either module remains independently
        # importable by tools and focused tests.
        from ..storage.mgr import StorageMgr

        return StorageMgr.canonical_binary_storage_key(
            execution_context,
            owner_type=_PLUGIN_ARTIFACT_OWNER_TYPE,
            owner=artifact_digest,
            key=_PLUGIN_ARTIFACT_KEY,
        )

    async def _store_artifact_package(
        self,
        execution_context: ExecutionContext,
        artifact_digest: str,
        artifact_package: bytes,
    ) -> None:
        """Persist one verified lbpkg in the existing tenant-scoped blob table."""

        if hashlib.sha256(artifact_package).hexdigest() != artifact_digest:
            raise ValueError('Plugin package digest does not match its desired state')
        unique_key = self._artifact_unique_key(execution_context, artifact_digest)

        async def store(execute) -> None:
            result = await execute(
                sqlalchemy.select(persistence_bstorage.BinaryStorage.value)
                .where(persistence_bstorage.BinaryStorage.workspace_uuid == execution_context.workspace_uuid)
                .where(persistence_bstorage.BinaryStorage.unique_key == unique_key)
            )
            existing_value = result.scalar_one_or_none()
            if existing_value is not None:
                if hashlib.sha256(bytes(existing_value)).hexdigest() != artifact_digest:
                    raise ValueError('Persisted plugin package failed digest verification')
                return
            await execute(
                sqlalchemy.insert(persistence_bstorage.BinaryStorage).values(
                    workspace_uuid=execution_context.workspace_uuid,
                    unique_key=unique_key,
                    key=_PLUGIN_ARTIFACT_KEY,
                    owner_type=_PLUGIN_ARTIFACT_OWNER_TYPE,
                    owner=artifact_digest,
                    value=artifact_package,
                )
            )

        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        if callable(tenant_uow):
            async with tenant_uow(execution_context.workspace_uuid) as uow:
                await store(uow.execute)
        else:
            await store(self.ap.persistence_mgr.execute_async)

    async def _load_artifact_package(
        self,
        execution_context: ExecutionContext,
        artifact_digest: str,
    ) -> bytes | None:
        unique_key = self._artifact_unique_key(execution_context, artifact_digest)
        statement = (
            sqlalchemy.select(persistence_bstorage.BinaryStorage.value)
            .where(persistence_bstorage.BinaryStorage.workspace_uuid == execution_context.workspace_uuid)
            .where(persistence_bstorage.BinaryStorage.unique_key == unique_key)
        )

        async def load(execute) -> bytes | None:
            result = await execute(statement)
            stored_value = result.scalar_one_or_none()
            if stored_value is None:
                return None
            artifact_package = bytes(stored_value)
            if hashlib.sha256(artifact_package).hexdigest() != artifact_digest:
                raise ValueError('Persisted plugin package failed digest verification')
            return artifact_package

        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        if callable(tenant_uow):
            async with tenant_uow(execution_context.workspace_uuid) as uow:
                return await load(uow.execute)
        return await load(self.ap.persistence_mgr.execute_async)

    async def _delete_artifact_if_unreferenced(
        self,
        execution_context: ExecutionContext,
        artifact_digest: str,
        *,
        execute=None,
    ) -> None:
        """Delete a tenant copy only after its last desired-state reference."""

        async def cleanup(run) -> None:
            result = await run(
                sqlalchemy.select(sqlalchemy.func.count())
                .select_from(persistence_plugin.PluginSetting)
                .where(persistence_plugin.PluginSetting.workspace_uuid == execution_context.workspace_uuid)
                .where(persistence_plugin.PluginSetting.artifact_digest == artifact_digest)
            )
            if int(result.scalar_one()) != 0:
                return
            await run(
                sqlalchemy.delete(persistence_bstorage.BinaryStorage)
                .where(persistence_bstorage.BinaryStorage.workspace_uuid == execution_context.workspace_uuid)
                .where(persistence_bstorage.BinaryStorage.owner_type == _PLUGIN_ARTIFACT_OWNER_TYPE)
                .where(persistence_bstorage.BinaryStorage.owner == artifact_digest)
            )

        if execute is not None:
            await cleanup(execute)
            return
        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        if callable(tenant_uow):
            async with tenant_uow(execution_context.workspace_uuid) as uow:
                await cleanup(uow.execute)
        else:
            await cleanup(self.ap.persistence_mgr.execute_async)

    async def _load_workspace_settings(
        self,
        execution_context: ExecutionContext,
    ) -> list[persistence_plugin.PluginSetting]:
        settings = await workspace_settings(self.ap.persistence_mgr, execution_context.workspace_uuid)
        return [setting for setting in settings if not persistence_plugin.is_retired_parser(setting)]

    async def _load_workspace_desired_states(
        self,
        execution_context: ExecutionContext,
        *,
        settings: list[persistence_plugin.PluginSetting] | None = None,
    ) -> tuple[PluginInstallationDesiredState, ...]:
        if settings is None:
            settings = await self._load_workspace_settings(execution_context)
        desired_states: list[PluginInstallationDesiredState] = []
        for setting in settings:
            if getattr(setting, 'tombstoned_at', None) or persistence_plugin.is_retired_parser(setting):
                continue
            binding = self._binding_from_setting(execution_context, setting)
            runtime_handler = getattr(self, 'handler', None)
            if runtime_handler is not None:
                runtime_handler.register_installation_binding(
                    binding,
                    plugin_author=setting.plugin_author,
                    plugin_name=setting.plugin_name,
                )
            desired_states.append(
                PluginInstallationDesiredState(
                    binding=binding,
                    enabled=setting.enabled,
                    execution_mode=self._execution_mode_from_setting(setting),
                )
            )
        return tuple(desired_states)

    async def _apply_desired_state(
        self,
        desired: PluginInstallationDesiredState,
        *,
        artifact_package: bytes | None = None,
    ) -> dict[str, Any]:
        runtime_handler = self._runtime_handler()
        result = await runtime_handler.apply_plugin_installation(
            desired.binding,
            artifact_package=artifact_package,
            enabled=desired.enabled,
            execution_mode=desired.execution_mode,
        )
        self._raise_apply_failure(desired, result)
        if result.get('state') != 'artifact_missing':
            self._installation_failures.pop(desired.binding.installation_uuid, None)
            return result
        execution_context = self._execution_from_binding(desired.binding)
        persisted_package = await self._load_artifact_package(
            execution_context,
            desired.binding.artifact_digest,
        )
        if persisted_package is None:
            if self.runtime_profile == 'oss_dev':
                self.ap.logger.warning(
                    'Keeping legacy OSS plugin installation %s on data/plugins; no durable lbpkg is available',
                    desired.binding.installation_uuid,
                )
                return result
            raise RuntimeError(
                f'Durable plugin artifact {desired.binding.artifact_digest} is missing for '
                f'installation {desired.binding.installation_uuid}'
            )
        repaired = await runtime_handler.apply_plugin_installation(
            desired.binding,
            artifact_package=persisted_package,
            enabled=desired.enabled,
            execution_mode=desired.execution_mode,
        )
        self._raise_apply_failure(desired, repaired)
        if repaired.get('state') == 'artifact_missing':
            raise RuntimeError(
                f'Runtime rejected durable plugin artifact for installation {desired.binding.installation_uuid}'
            )
        self._installation_failures.pop(desired.binding.installation_uuid, None)
        return repaired

    @staticmethod
    def _runtime_failure_fields(
        installation_uuid: str,
        value: Any,
    ) -> tuple[str, str, str]:
        if not isinstance(value, dict):
            return (
                installation_uuid,
                'runtime_installation_failed',
                ('Plugin Runtime returned a malformed installation failure'),
            )
        reported_uuid = str(value.get('installation_uuid') or installation_uuid).strip()
        if reported_uuid != installation_uuid:
            return (
                installation_uuid,
                'runtime_installation_failed',
                ('Plugin Runtime returned a mismatched installation failure'),
            )
        error_code = str(value.get('error_code') or 'runtime_installation_failed').strip()
        if (
            not error_code
            or len(error_code) > 64
            or not error_code.isascii()
            or any(not (character.isalnum() or character in {'_', '-'}) for character in error_code)
        ):
            error_code = 'runtime_installation_failed'
        message = 'Plugin Runtime failed to apply the desired installation'
        candidate = str(value.get('message') or '').replace('\r', ' ').replace('\n', ' ').strip()
        if candidate:
            message = candidate[:512]
        return installation_uuid, error_code, message

    def _raise_apply_failure(
        self,
        desired: PluginInstallationDesiredState,
        result: dict[str, Any],
    ) -> None:
        if result.get('state') != 'failed':
            return
        installation_uuid, error_code, message = self._runtime_failure_fields(
            desired.binding.installation_uuid,
            result,
        )
        failure = {
            'installation_uuid': installation_uuid,
            'error_code': error_code,
            'message': message,
            # When the failure actually happened. The ops reporter must publish this
            # instead of its own sampling time, otherwise every sample re-stamps the
            # same failure with the newest report time.
            'failed_at': _utc_now_iso(),
        }
        self._installation_failures[installation_uuid] = failure
        self.ap.logger.error(
            'Plugin installation %s failed during apply [%s]: %s',
            installation_uuid,
            error_code,
            message,
        )
        raise PluginInstallationFailedError(
            installation_uuid,
            error_code,
            message,
        )

    def _record_reconcile_failures(
        self,
        desired_states: dict[str, PluginInstallationDesiredState],
        result: dict[str, Any],
    ) -> None:
        reported = result.get('failed_installations', [])
        if not isinstance(reported, list):
            self.ap.logger.error('Plugin Runtime returned malformed failed_installations during reconcile')
            reported = []

        failures: dict[str, dict[str, str]] = {}
        for value in reported:
            requested_uuid = str(value.get('installation_uuid') or '').strip() if isinstance(value, dict) else ''
            if requested_uuid not in desired_states:
                self.ap.logger.error(
                    'Plugin Runtime reported failure for unknown installation %s',
                    requested_uuid or '<missing>',
                )
                continue
            installation_uuid, error_code, message = self._runtime_failure_fields(
                requested_uuid,
                value,
            )
            failure = {
                'installation_uuid': installation_uuid,
                'error_code': error_code,
                'message': message,
                # See _raise_apply_failure: never let the reporter substitute its own
                # sampling time for the moment the failure was observed.
                'failed_at': _utc_now_iso(),
            }
            failures[installation_uuid] = failure
            previous = self._installation_failures.get(installation_uuid) or {}
            if {key: value for key, value in previous.items() if key != 'failed_at'} != {
                key: value for key, value in failure.items() if key != 'failed_at'
            }:
                self.ap.logger.error(
                    'Plugin installation %s failed during reconcile [%s]: %s',
                    installation_uuid,
                    error_code,
                    message,
                )

        for installation_uuid in tuple(self._installation_failures):
            if installation_uuid not in failures:
                self._installation_failures.pop(installation_uuid, None)
        self._installation_failures.update(failures)

    def _record_reconcile_outcome(self, started_at: str, duration_ms: float, result: dict[str, Any]) -> None:
        """Expose the last reconcile outcome for the runtime ops sample."""

        failed = result.get('failed_installations')
        missing = result.get('missing_artifacts')
        failed_installations = len(failed) if isinstance(failed, list) else 0
        missing_artifacts = len(missing) if isinstance(missing, list) else 0
        self._reconcile_summary = {
            'last_started_at': started_at,
            'last_duration_ms': int(max(duration_ms, 0.0)),
            'last_ok': failed_installations == 0 and missing_artifacts == 0,
            'failed_installations': failed_installations,
            'missing_artifacts': missing_artifacts,
        }

    async def _repair_reconcile_missing_artifacts(
        self,
        desired_states: dict[str, PluginInstallationDesiredState],
        result: dict[str, Any],
    ) -> None:
        for installation_uuid in result.get('missing_artifacts', []):
            desired = desired_states.get(str(installation_uuid))
            if desired is None:
                raise RuntimeError(f'Runtime reported an unknown missing installation {installation_uuid}')
            execution_context = self._execution_from_binding(desired.binding)
            persisted_package = await self._load_artifact_package(
                execution_context,
                desired.binding.artifact_digest,
            )
            if persisted_package is None:
                if self.runtime_profile == 'oss_dev':
                    self.ap.logger.warning(
                        'Keeping legacy OSS plugin installation %s on data/plugins; no durable lbpkg is available',
                        desired.binding.installation_uuid,
                    )
                    continue
                raise RuntimeError(
                    f'Durable plugin artifact {desired.binding.artifact_digest} is missing for '
                    f'installation {desired.binding.installation_uuid}'
                )
            try:
                await self._apply_desired_state(
                    desired,
                    artifact_package=persisted_package,
                )
            except PluginInstallationFailedError as exc:
                failures = result.setdefault('failed_installations', [])
                if not any(
                    isinstance(item, dict) and item.get('installation_uuid') == exc.installation_uuid
                    for item in failures
                ):
                    failures.append(
                        {
                            'installation_uuid': exc.installation_uuid,
                            'error_code': exc.error_code,
                            'message': exc.runtime_message,
                        }
                    )

    def _schedule_marketplace_upgrade(self) -> None:
        """Start the operator-configured Marketplace upgrade once per process."""

        if getattr(self, '_marketplace_upgrade_task', None) is not None:
            return
        from .marketplace_upgrade import MarketplaceUpgradeConfig, run_configured_sweep

        if MarketplaceUpgradeConfig.from_instance_config(self.ap.instance_config.data) is None:
            return

        async def sweep() -> None:
            try:
                await run_configured_sweep(self.ap)
            except Exception as exc:
                self.ap.logger.error(f'Marketplace upgrade sweep failed: {exc!r}')

        self._marketplace_upgrade_task = asyncio.create_task(sweep(), name='plugin-marketplace-upgrade')

    async def _prepare_connected_runtime(self) -> None:
        """Handshake follow-up: pin OSS compatibility, then replay authority."""

        runtime_handler = self._runtime_handler()
        workspace_service = getattr(self.ap, 'workspace_service', None)
        if workspace_service is None:
            raise RuntimeError('Plugin Runtime requires the Workspace projection service')

        if self.runtime_profile == 'shared':
            await self.reconcile_projected_workspaces()
            self._schedule_marketplace_upgrade()
            self._start_tombstone_sweep()
            return

        if self.runtime_profile == 'oss_dev':
            local_binding = await workspace_service.get_local_execution_binding()
            execution_context = self._execution_from_binding(local_binding)
            bridge = self._legacy_oss_bridge_binding(execution_context)
            # One fully-bound action releases the SDK's deliberately retained
            # pre-v4 data/plugins/debug compatibility path. Shared mode never
            # creates this bridge.
            with runtime_handler.installation_scope(bridge):
                await runtime_handler.list_plugins()
            desired_states = await self._load_workspace_desired_states(execution_context)
            self._workspace_installations[execution_context.workspace_uuid] = {
                state.binding.installation_uuid for state in desired_states
            }
            self._known_desired_states.update({state.binding.installation_uuid: state for state in desired_states})

        reconcile_timeout_seconds = max(
            300.0, self._runtime_connect_timeout(self.ap.instance_config.data.get('plugin', {}))
        )
        reconcile_started_at = _utc_now_iso()
        reconcile_started_monotonic = time.monotonic()
        result = await runtime_handler.reconcile_plugin_installations(
            tuple(self._known_desired_states.values()),
            timeout=reconcile_timeout_seconds,
        )
        await self._repair_reconcile_missing_artifacts(self._known_desired_states, result)
        self._record_reconcile_failures(self._known_desired_states, result)
        self._record_reconcile_outcome(
            reconcile_started_at,
            (time.monotonic() - reconcile_started_monotonic) * 1000.0,
            result,
        )

        self._start_tombstone_sweep()

    def _start_tombstone_sweep(self):
        from .tombstone import options, sweep_loop

        if options(self.ap).get('enabled') and getattr(self, '_tombstone_task', None) is None:
            self._tombstone_task = asyncio.create_task(sweep_loop(self.ap), name='plugin-tombstone-sweep')

    async def reconcile_projected_workspaces(
        self,
        contexts: typing.Iterable[ExecutionContext] | None = None,
    ) -> dict[str, Any]:
        """Replay a closed control plane's complete projected Workspace set.

        Plugin rows always originate in a tenant UoW. Only the first connection
        can reuse startup rows, after checking current placement under the gate.
        """

        runtime_handler = self._runtime_handler()
        started_at = time.monotonic()
        started_at_iso = _utc_now_iso()
        async with self._state_lock:
            all_states: dict[str, PluginInstallationDesiredState] = {}
            workspace_installations: dict[str, set[str]] = {}
            if contexts is None:

                async def load(binding, settings):
                    context = self._execution_from_binding(binding)
                    return context, await self._load_workspace_desired_states(context, settings=settings)

                loaded = await self.ap.workspace_service.read_plugin_workspaces(load)
            else:
                loaded = await self._load_projected_workspaces(list(contexts))
            workspace_count = len(loaded)
            for execution_context, states in loaded:
                installation_ids = {state.binding.installation_uuid for state in states}
                if installation_ids:
                    # A newly registered Cloud Workspace normally has no
                    # plugins. Avoid retaining an empty set for every account.
                    workspace_installations[execution_context.workspace_uuid] = installation_ids
                for state in states:
                    if state.binding.installation_uuid in all_states:
                        raise ValueError('Duplicate plugin installation UUID across projected Workspaces')
                    all_states[state.binding.installation_uuid] = state
            reconcile_timeout_seconds = max(
                300.0, self._runtime_connect_timeout(self.ap.instance_config.data.get('plugin', {}))
            )
            if contexts is None:
                self.ap.workspace_service.require_active_projection()
            load_seconds = time.monotonic() - started_at
            result = await runtime_handler.reconcile_plugin_installations(
                tuple(all_states.values()),
                timeout=reconcile_timeout_seconds,
            )
            runtime_seconds = time.monotonic() - started_at - load_seconds
            await self._repair_reconcile_missing_artifacts(all_states, result)
            self._record_reconcile_failures(all_states, result)
            self._record_reconcile_outcome(
                started_at_iso,
                (time.monotonic() - started_at) * 1000.0,
                result,
            )
            for installation_uuid, previous in tuple(self._known_desired_states.items()):
                if installation_uuid not in all_states:
                    runtime_handler.unregister_installation_binding(previous.binding)
            self._known_desired_states = all_states
            self._workspace_installations = workspace_installations
            self._invalidate_workspace_caches()
            self.ap.logger.info(
                'Shared plugin runtime reconcile completed: workspaces=%d desired_installations=%d '
                'elapsed_seconds=%.3f core_load_seconds=%.3f runtime_apply_seconds=%.3f',
                workspace_count,
                len(all_states),
                time.monotonic() - started_at,
                load_seconds,
                runtime_seconds,
            )
            return result

    async def _load_projected_workspaces(
        self,
        contexts: list[ExecutionContext],
    ) -> list[tuple[ExecutionContext, tuple[PluginInstallationDesiredState, ...]]]:
        """Validate and read every projected Workspace for one reconcile.

        Each Workspace is validated and read inside a single tenant transaction
        (both helpers join it) instead of two, and a few Workspaces are read
        concurrently. Results keep the caller's order so duplicate detection
        and the desired-state replay stay deterministic.
        """

        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        limiter = asyncio.Semaphore(_RECONCILE_WORKSPACE_READ_CONCURRENCY)

        async def load_one(
            context: ExecutionContext,
        ) -> tuple[ExecutionContext, tuple[PluginInstallationDesiredState, ...]]:
            async with limiter:
                workspace_uuid = require_workspace_uuid(context)
                scope = tenant_uow(workspace_uuid) if callable(tenant_uow) else contextlib.nullcontext()
                async with scope:
                    execution_context = await self._validate_execution_context(context)
                    states = await self._load_workspace_desired_states(execution_context)
                return execution_context, states

        tasks = [asyncio.create_task(load_one(context)) for context in contexts]
        try:
            return list(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _validate_execution_context(self, context: TenantContext) -> ExecutionContext:
        workspace_uuid = require_workspace_uuid(context)
        instance_uuid = str(getattr(context, 'instance_uuid', '') or '').strip()
        generation = getattr(context, 'placement_generation', None)
        if not instance_uuid or isinstance(generation, bool) or not isinstance(generation, int) or generation <= 0:
            raise WorkspaceNotFoundError('Plugin resource not found')
        binding = await self.ap.workspace_service.get_execution_binding(
            workspace_uuid,
            expected_generation=generation,
        )
        if binding.instance_uuid != instance_uuid:
            raise WorkspaceNotFoundError('Plugin resource not found')
        return ExecutionContext(
            instance_uuid=instance_uuid,
            workspace_uuid=workspace_uuid,
            placement_generation=generation,
            bot_uuid=getattr(context, 'bot_uuid', None),
            pipeline_uuid=getattr(context, 'pipeline_uuid', None),
            query_uuid=getattr(context, 'query_uuid', None),
            trigger_principal=getattr(context, 'principal', None),
            entitlement_revision=getattr(context, 'entitlement_revision', 0),
        )

    async def _synchronize_workspace(
        self, execution_context: ExecutionContext
    ) -> tuple[list[persistence_plugin.PluginSetting] | None, int | None]:
        if not self.is_enable_plugin or not hasattr(self, 'handler'):
            return None, None
        runtime_handler = self._runtime_handler()
        changed = False
        sync_revision: int | None = None
        sync_revision_before: int | None = None
        invalidate_caches = getattr(self, '_invalidate_workspace_caches', None)
        async with self._state_lock:
            sync_revision_before = getattr(self, '_workspace_sync_revision', None)
            # Read the durable desired state while holding the same gate used by
            # install/remove bookkeeping. Otherwise a request can load a stale
            # pre-install snapshot, wait for the installer to publish its
            # in-memory state, and then incorrectly remove that new binding.
            settings = await self._load_workspace_settings(execution_context)
            desired_states = await self._load_workspace_desired_states(execution_context, settings=settings)
            desired_by_uuid = {state.binding.installation_uuid: state for state in desired_states}
            settings_by_uuid = {setting.installation_uuid: setting for setting in settings}
            previous_ids = set(self._workspace_installations.get(execution_context.workspace_uuid, set()))
            for installation_uuid in previous_ids - set(desired_by_uuid):
                changed = True
                previous = self._known_desired_states.get(installation_uuid)
                if previous is not None:
                    if getattr(settings_by_uuid.get(installation_uuid), 'tombstoned_at', None):
                        await runtime_handler.remove_plugin_installation(previous.binding, tombstone=True)
                    else:
                        await runtime_handler.remove_plugin_installation(previous.binding)
                    runtime_handler.unregister_installation_binding(previous.binding)
                    self._known_desired_states.pop(installation_uuid, None)
                    self._installation_failures.pop(installation_uuid, None)

            for installation_uuid, desired in desired_by_uuid.items():
                if self._known_desired_states.get(installation_uuid) == desired:
                    continue
                setting = settings_by_uuid.get(installation_uuid)
                if setting is None:
                    # Preserve the legacy StopIteration behavior for malformed
                    # state while keeping the normal path O(1).
                    setting = next(item for item in settings if item.installation_uuid == installation_uuid)
                if setting.permission_declaration is None:
                    from ..api.application.plugin_permissions import warn_compatibility

                    await warn_compatibility(
                        self.ap, execution_context.workspace_uuid, f'{setting.plugin_author}/{setting.plugin_name}'
                    )
                changed = True
                try:
                    await self._apply_desired_state(desired)
                except PluginInstallationFailedError:
                    # The failure is retained per installation. Do not repeat the
                    # same apply on every request: it can install dependencies for
                    # minutes while holding the instance-wide state lock. A changed
                    # desired state or a Runtime reconcile retries it.
                    if callable(invalidate_caches):
                        invalidate_caches(execution_context.workspace_uuid)
                self._known_desired_states[installation_uuid] = desired
            if desired_by_uuid:
                self._workspace_installations[execution_context.workspace_uuid] = set(desired_by_uuid)
            else:
                self._workspace_installations.pop(
                    execution_context.workspace_uuid,
                    None,
                )
            if changed and callable(invalidate_caches):
                invalidate_caches(execution_context.workspace_uuid)
            sync_revision = getattr(self, '_workspace_sync_revision', sync_revision_before)
        if changed:
            await self._refresh_platform_commands(execution_context)
        return settings, sync_revision

    async def _current_execution_context(self) -> ExecutionContext:
        current = self._execution_context.get()
        if current is not None:
            return current
        if self.runtime_profile != 'oss_dev':
            raise WorkspaceNotFoundError('Plugin resource not found')
        binding = await self.ap.workspace_service.get_local_execution_binding()
        current = self._execution_from_binding(binding)
        self._execution_context.set(current)
        await self._synchronize_workspace(current)
        return current

    async def heartbeat_loop(self):
        failures = 0
        while not self._closing:
            await asyncio.sleep(_HEARTBEAT_INTERVAL_SEC)
            try:
                await self.ping_plugin_runtime()
                failures = 0
                self.ap.logger.debug('Heartbeat to plugin runtime success.')
            except Exception as e:
                failures += 1
                self.ap.logger.warning(
                    f'Plugin runtime heartbeat failed ({failures}/{_HEARTBEAT_FAILURE_THRESHOLD}): {e}'
                )
                if failures >= _HEARTBEAT_FAILURE_THRESHOLD:
                    self._connected.clear()
                    self.schedule_reconnect()
                    failures = 0

    async def initialize(self):
        try:
            await self._connect_runtime()
        finally:
            # A failed transport or handshake may never reach reconciliation.
            if self.runtime_profile == 'shared':
                self.ap.workspace_service.discard_startup_plugins()

    async def _connect_runtime(self):
        if not self.is_enable_plugin:
            self.ap.logger.info('Plugin system is disabled.')
            return
        self.runtime_identity = RuntimeIdentity(
            instance_uuid=constants.instance_id,
            runtime_id=self._runtime_id,
        )
        self.worker_policy = self._load_worker_policy()
        plugin_config = self.ap.instance_config.data.get('plugin', {})
        connect_timeout_seconds = self._runtime_connect_timeout(plugin_config)

        async with self._lifecycle_lock:
            if self._closing:
                raise PluginRuntimeNotConnectedError('Plugin runtime connector is shutting down')
            if self._connected.is_set() and hasattr(self, 'handler'):
                return

            self.runtime_ops_reporter.start()
            self._generation += 1
            generation = self._generation
            await self._stop_transport()
            self._connected = asyncio.Event()
            connect_errors: list[Exception] = []

            async def new_connection_callback(
                connection: base_connection.Connection,
            ):
                if generation != self._generation or self._closing:
                    await connection.close()
                    return
                connection_ready = False
                disconnect_notified = False

                async def notify_disconnect() -> None:
                    nonlocal disconnect_notified
                    if (
                        connection_ready
                        and not disconnect_notified
                        and generation == self._generation
                        and not self._closing
                    ):
                        disconnect_notified = True
                        self._connected.clear()
                        await self.runtime_disconnect_callback(self)

                async def disconnect_callback(
                    rchandler: handler.RuntimeConnectionHandler,
                ) -> bool:
                    await notify_disconnect()
                    return False

                runtime_handler = handler.RuntimeConnectionHandler(
                    connection,
                    disconnect_callback,
                    self.ap,
                )
                self.handler = runtime_handler
                self.handler_task = asyncio.create_task(runtime_handler.run())
                try:
                    await runtime_handler.ping()
                    if self.runtime_identity is None or self.worker_policy is None:  # pragma: no cover
                        raise RuntimeError('Plugin Runtime identity or worker policy was not loaded')
                    space_url = self.ap.instance_config.data.get('space', {}).get('url', '').rstrip('/')
                    await runtime_handler.set_runtime_config(
                        runtime_identity=self.runtime_identity,
                        worker_policy=self.worker_policy,
                        runtime_profile=self.runtime_profile,
                        cloud_service_url=space_url or None,
                    )
                    if space_url:
                        self.ap.logger.info(f'Pushed marketplace URL to plugin runtime: {space_url}')
                    await self._prepare_connected_runtime()
                    if generation == self._generation and not self._closing:
                        connection_ready = True
                        self._connected.set()
                        self.ap.logger.info('Connected to instance-scoped plugin runtime.')
                    await self.handler_task
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if not self._connected.is_set():
                        connect_errors.append(exc)
                        self._connected.set()
                finally:
                    if generation == self._generation and not self._closing:
                        self._connected.clear()
                        if getattr(self, 'handler', None) is runtime_handler:
                            del self.handler
                        await notify_disconnect()

            task_coro: typing.Coroutine[Any, Any, Any]
            transport = self.select_runtime_transport(standalone=platform.use_websocket_to_connect_plugin_runtime())
            if transport == 'websocket':
                self.ap.logger.info('use websocket to connect to plugin runtime')
                control_headers = self._control_headers()
                ws_url = self.ap.instance_config.data.get('plugin', {}).get(
                    'runtime_ws_url',
                    'ws://langbot_plugin_runtime:5400/control/ws',
                )

                async def connection_failed(
                    ctrl: ws_client_controller.WebSocketClientController,
                    exc: Exception | None = None,
                ) -> None:
                    del ctrl
                    connect_errors.append(exc or RuntimeError('WebSocket connection failed'))
                    self._connected.set()

                self.ctrl = ws_client_controller.WebSocketClientController(
                    ws_url=ws_url,
                    make_connection_failed_callback=connection_failed,
                    additional_headers=control_headers,
                )
                task_coro = self.ctrl.run(new_connection_callback)
            else:
                self.ap.logger.info('use stdio to connect to plugin runtime')
                debug_port = self._managed_runtime_debug_port()
                self.ctrl = stdio_client_controller.StdioClientController(
                    command=sys.executable,
                    args=[
                        '-m',
                        'langbot_plugin.cli.__init__',
                        'rt',
                        '-s',
                        '--ws-debug-port',
                        str(debug_port),
                    ],
                    env=os.environ.copy(),
                    capture_stderr=False,
                )
                task_coro = self.ctrl.run(new_connection_callback)

            self._transport_task = asyncio.create_task(task_coro)
            try:
                await asyncio.wait_for(self._connected.wait(), timeout=connect_timeout_seconds)
            except asyncio.TimeoutError as exc:
                await self._stop_transport()
                raise PluginRuntimeNotConnectedError(
                    self._runtime_connect_timeout_error(connect_timeout_seconds)
                ) from exc
            if connect_errors:
                await self._stop_transport()
                raise PluginRuntimeNotConnectedError(f'Plugin runtime connection failed: {connect_errors[-1]}')

            if self.heartbeat_task is None or self.heartbeat_task.done():
                self.heartbeat_task = asyncio.create_task(self.heartbeat_loop())

    def schedule_reconnect(self) -> None:
        if self._closing or not self.is_enable_plugin:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        delay = 1.0
        try:
            while not self._closing:
                try:
                    await self.initialize()
                    return
                except Exception as exc:
                    self.ap.logger.warning(f'Plugin runtime reconnection failed: {exc}; retrying in {delay:.0f}s')
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, _RECONNECT_MAX_DELAY_SEC)
        finally:
            self._reconnect_task = None

    async def _stop_managed_runtime(self) -> None:
        # The local Runtime handles SIGTERM by shutting down its plugins and
        # closing its control connection. Closing stdin first races that hook.
        conn = getattr(getattr(self, 'handler', None), 'conn', None)
        ctrl = getattr(self, 'ctrl', None)
        if os.name != 'posix' or not isinstance(conn, StdioConnection) or getattr(ctrl, 'connection', None) is not conn:
            return
        process = conn.process
        if process is None or getattr(ctrl, 'process', None) is not process or process.returncode is not None:
            return
        if conn.expecting_eof or conn.stdout.at_eof():
            return
        try:
            process.terminate()
            conn.expecting_eof = True
            async with asyncio.timeout(_MANAGED_RUNTIME_SHUTDOWN_SECONDS):
                code = await process.wait()
        except OSError as exc:
            self.ap.logger.error(f'Plugin Runtime shutdown failed ({type(exc).__name__})')
        else:
            if code != 0:
                self.ap.logger.error(f'Plugin Runtime exited with code {code} during shutdown')

    async def _stop_transport(self) -> None:
        self._connected.clear()
        self._invalidate_workspace_caches()
        runtime_handler = getattr(self, 'handler', None)
        if runtime_handler is not None:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await runtime_handler.close()
            if getattr(self, 'handler', None) is runtime_handler:
                del self.handler
        tasks = [
            task
            for task in (
                getattr(self, 'handler_task', None),
                self._transport_task,
            )
            if task is not None and task is not asyncio.current_task()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._transport_task = None
        if hasattr(self, 'handler_task'):
            del self.handler_task
        close_ctrl = getattr(getattr(self, 'ctrl', None), 'close', None)
        if close_ctrl is not None:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await close_ctrl()

    async def aclose(self) -> None:
        self._closing = True
        sweep_task = getattr(self, '_tombstone_task', None)
        if sweep_task is not None:
            sweep_task.cancel()
            await asyncio.gather(sweep_task, return_exceptions=True)
            self._tombstone_task = None
        self._generation += 1
        reconnect_task = self._reconnect_task
        self._reconnect_task = None
        if reconnect_task is not None and reconnect_task is not asyncio.current_task():
            reconnect_task.cancel()
            await asyncio.gather(reconnect_task, return_exceptions=True)
        if self.heartbeat_task is not None:
            self.heartbeat_task.cancel()
            await asyncio.gather(self.heartbeat_task, return_exceptions=True)
            self.heartbeat_task = None
        self._connected.clear()
        try:
            await self._stop_managed_runtime()
        finally:
            await self._stop_transport()
            await self.runtime_ops_reporter.stop()

    @staticmethod
    def _runtime_port_from_url(url: str, *, default: int) -> int:
        """Extract a TCP port from a WebSocket/HTTP URL, falling back to *default*."""
        try:
            parsed = urlparse(url if '://' in url else f'//{url}')
            return parsed.port or default
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _runtime_debug_port_from_url(debug_url: str) -> int:
        """Extract the local plugin runtime debug port from its display URL."""
        return PluginRuntimeConnector._runtime_port_from_url(debug_url, default=5401)

    def _managed_runtime_debug_port(self) -> int:
        """Resolve the debug port for a Core-managed Runtime subprocess.

        Docker/standalone deployments keep listening on their own configured
        ports; this helper only affects the stdio launch path, where LangBot
        starts Runtime itself. The debug port follows
        ``plugin.display_plugin_debug_url`` so a second Core instance can avoid
        ``Address already in use`` on the default 5401 without editing CLI
        flags by hand.
        """
        plugin_config = self.ap.instance_config.data.get('plugin') or {}
        debug_url = plugin_config.get('display_plugin_debug_url') or 'ws://localhost:5401/plugin/debug/ws'
        return self._runtime_debug_port_from_url(str(debug_url))

    async def initialize_plugins(self):
        pass

    async def _refresh_runner_registry(self) -> None:
        try:
            await self._refresh_registered_runners()
        finally:
            # Platform command menus are best-effort and must not fail plugin lifecycle operations.
            try:
                await self._refresh_platform_commands(await self._current_execution_context())
            except Exception as e:
                self.ap.logger.warning(f'Failed to refresh platform commands: {e}')

    async def _refresh_registered_runners(self) -> None:
        registry = getattr(self.ap, 'runner_registry', None)
        if registry is None:
            return
        try:
            await registry.refresh(await self._current_execution_context())
        except Exception as e:
            self.ap.logger.warning(f'Failed to refresh agent runner registry: {e}')

    async def _refresh_platform_commands(self, context):
        manager = getattr(self.ap, 'platform_mgr', None)
        sync = getattr(manager, 'sync_workspace_commands', None)
        if callable(sync):
            # Runtime reconnects and plugin tasks reach this without a request scope.
            async with self._public_tenant_scope(context.workspace_uuid):
                await sync(context)

    async def ping_plugin_runtime(self):
        return await self._runtime_handler().ping()

    async def _prepare_workspace_context(
        self, context: TenantContext, *, synchronize: bool = True
    ) -> tuple[ExecutionContext, list[persistence_plugin.PluginSetting] | None]:
        execution_context = await self._validate_execution_context(context)
        self._execution_context.set(execution_context)
        if not self.is_enable_plugin or not synchronize:
            return execution_context, None
        if not self._runtime_available():
            reconnect_task = self._reconnect_task
            if reconnect_task is not None and not reconnect_task.done():
                timeout = min(
                    self._runtime_connect_timeout(self.ap.instance_config.data.get('plugin', {})),
                    _RECONNECT_REQUEST_WAIT_SECONDS,
                )
                try:
                    await asyncio.wait_for(asyncio.shield(reconnect_task), timeout=timeout)
                except asyncio.TimeoutError as exc:
                    raise PluginRuntimeNotConnectedError(
                        f'Plugin runtime is reconnecting; not ready after {timeout:g} seconds. '
                        'Please retry the message shortly.'
                    ) from exc
        if not self._runtime_available():
            raise PluginRuntimeNotConnectedError('Plugin runtime is not connected')
        cached_settings = self._cached_workspace_settings(execution_context)
        if cached_settings is not None:
            return execution_context, cached_settings
        sync_result = await self._synchronize_workspace(execution_context)
        if isinstance(sync_result, tuple) and len(sync_result) == 2:
            settings, sync_revision = sync_result
        else:
            settings, sync_revision = sync_result, None
        if sync_revision is not None and sync_revision == self._workspace_sync_revision:
            self._cache_workspace_settings(execution_context, settings)
        return execution_context, settings

    async def require_workspace_context(self, context: TenantContext) -> ExecutionContext:
        """Validate and select one Workspace for this asyncio request task."""
        execution_context, _settings = await self._prepare_workspace_context(context)
        return execution_context

    async def validate_workspace_context(self, context: TenantContext) -> ExecutionContext:
        """Validate Workspace placement without requiring a connected Plugin Runtime."""
        return await self._validate_execution_context(context)

    def _inspect_plugin_package(
        self,
        file_bytes: bytes,
        task_context: taskmgr.TaskContext | None,
    ) -> tuple[str | None, str | None]:
        """Extract plugin identity and dependency metadata from a plugin package."""
        plugin_author = None
        plugin_name = None

        try:
            manifest, dependencies, archive_names = inspect_plugin_archive_metadata(
                file_bytes,
                require_manifest=False,
            )
            metadata = manifest.get('metadata', {})
            if isinstance(metadata, dict):
                plugin_author = metadata.get('author')
                plugin_name = metadata.get('name')
            has_requirements = any(
                name.replace('\\', '/').lower().endswith('requirements.txt') for name in archive_names
            )
            if task_context is not None and has_requirements:
                task_context.metadata['deps_total'] = len(dependencies)
                task_context.metadata['deps_list'] = dependencies
        except Exception:
            pass

        return plugin_author, plugin_name

    async def _operation_bindings(
        self,
        *,
        include_plugins: list[str] | None = None,
        include_disabled: bool = False,
        settings: list[persistence_plugin.PluginSetting] | None = None,
    ) -> list[InstallationBinding]:
        execution_context = await self._current_execution_context()
        if settings is None:
            settings = await self._load_workspace_settings(execution_context)
        bindings: list[InstallationBinding] = (
            [self._legacy_oss_bridge_binding(execution_context)] if self.runtime_profile == 'oss_dev' else []
        )
        if include_plugins is not None:
            position = {name: index for index, name in enumerate(include_plugins)}
            settings = sorted(
                settings, key=lambda item: position.get(f'{item.plugin_author}/{item.plugin_name}', len(position))
            )
        for setting in settings:
            plugin_id = f'{setting.plugin_author}/{setting.plugin_name}'
            if getattr(setting, 'tombstoned_at', None) or (not include_disabled and not setting.enabled):
                continue
            if include_plugins is not None and plugin_id not in include_plugins:
                continue
            if self.runtime_profile == 'oss_dev' and (
                not isinstance(setting.install_info, dict)
                or setting.install_info.get('_artifact_storage') != _PLUGIN_ARTIFACT_STORAGE_MARKER
            ):
                continue
            bindings.append(self._binding_from_setting(execution_context, setting))
        return bindings

    async def _ready_retrieval_settings(
        self, context: ExecutionContext
    ) -> tuple[ExecutionContext, list[persistence_plugin.PluginSetting]] | None:
        """Read placement and installations together for an already synchronized workspace."""
        if (
            context.query_uuid
            or not self.is_enable_plugin
            or not self._runtime_available()
            or self._state_lock.locked()
            or not self._workspace_installations.get(context.workspace_uuid)
        ):
            return None

        revision = self._workspace_sync_revision
        handler = self.handler
        tenant_uow = getattr(getattr(self.ap, 'persistence_mgr', None), 'tenant_uow', None)
        if not callable(tenant_uow):
            return None
        async with tenant_uow(require_workspace_uuid(context)) as uow:
            execution = await self._validate_execution_context(context)
            # Configuration, grants and manifest permission snapshots are not
            # dispatch inputs. Host callbacks still read the live grants.
            plugin = persistence_plugin.PluginSetting.__table__.c
            statement = sqlalchemy.select(
                plugin.plugin_author,
                plugin.plugin_name,
                plugin.installation_uuid,
                plugin.runtime_revision,
                plugin.artifact_digest,
                plugin.enabled,
                plugin.install_info,
                plugin.tombstoned_at,
            ).where(plugin.workspace_uuid == execution.workspace_uuid)
            rows = (await uow.execute(statement)).mappings().all()

        # An unlocked read may only confirm existing state. Reconciliation must
        # always re-read under the install/remove lock before changing anything.
        if (
            self._state_lock.locked()
            or self._workspace_sync_revision != revision
            or not self._runtime_available()
            or self.handler is not handler
        ):
            return None
        settings = [
            persistence_plugin.PluginSetting(**row)
            for row in rows
            if (row['plugin_author'], row['plugin_name']) != persistence_plugin.GENERAL_PARSERS
        ]
        active = [setting for setting in settings if setting.tombstoned_at is None]
        known = self._workspace_installations.get(execution.workspace_uuid)
        if {setting.installation_uuid for setting in active} != known:
            return None
        for setting in active:
            # An interrupted apply can leave the handler ahead of the connector.
            binding = self._matching_runtime_binding(execution, setting)
            if binding is None or not handler.has_installation_binding(
                binding, plugin_author=setting.plugin_author, plugin_name=setting.plugin_name
            ):
                return None
        self._execution_context.set(execution)
        return execution, settings

    async def _setting_for_plugin(
        self,
        plugin_author: str,
        plugin_name: str,
        *,
        require_enabled: bool = False,
        context: ExecutionContext | None = None,
    ) -> tuple[ExecutionContext, persistence_plugin.PluginSetting]:
        settings = None
        if context is None:
            execution_context = await self._current_execution_context()
        elif ready := await self._ready_retrieval_settings(context):
            execution_context, settings = ready
        else:
            revision = self._workspace_sync_revision
            execution_context, settings = await self._prepare_workspace_context(context)
            if not self.is_enable_plugin:
                # Preparation skips disabled runtimes. Preserve the 503 before looking up the installation.
                self._runtime_handler()
            # Only reuse a fresh read from this dispatch. A query cache hit may
            # predate revocation, and reconciliation can wait on Runtime RPCs.
            if (
                self._workspace_sync_cache_key(execution_context) is not None
                or revision != self._workspace_sync_revision
            ):
                settings = None
        if settings is None:
            settings = await self._load_workspace_settings(execution_context)
        return execution_context, self._select_setting(settings, plugin_author, plugin_name, require_enabled)

    async def runner_installations(self, context: ExecutionContext, author: str, name: str):
        """Share the Runner's fresh grant read with automatic retrieval and context providers."""
        execution = await self.require_workspace_context(context)
        settings = await self._load_workspace_settings(execution)
        return self._select_setting(settings, author, name, True), settings

    @staticmethod
    def _select_setting(settings, plugin_author: str, plugin_name: str, require_enabled: bool):
        for setting in settings:
            if setting.plugin_author == plugin_author and setting.plugin_name == plugin_name:
                if require_enabled and getattr(setting, 'tombstoned_at', None):
                    raise PluginTombstonedError(
                        f'Plugin {plugin_author}/{plugin_name} was unloaded due to inactivity. Reinstall it in the workspace.'
                    )
                if require_enabled and not setting.enabled:
                    from ..api.application.plugin_permissions import fail

                    fail('permission_denied', f'Plugin {plugin_author}/{plugin_name} is disabled')
                return setting
        raise PluginNotInstalledError(f'Plugin {plugin_author}/{plugin_name} is not installed in this Workspace')

    async def _target_binding(
        self,
        plugin_author: str,
        plugin_name: str,
        *,
        require_enabled: bool = True,
        context: ExecutionContext | None = None,
    ) -> InstallationBinding:
        execution_context, setting = await self._setting_for_plugin(
            plugin_author,
            plugin_name,
            require_enabled=require_enabled,
            context=context,
        )
        if self.runtime_profile == 'oss_dev' and (
            not isinstance(setting.install_info, dict)
            or setting.install_info.get('_artifact_storage') != _PLUGIN_ARTIFACT_STORAGE_MARKER
        ):
            return self._legacy_oss_bridge_binding(execution_context)
        return self._binding_from_setting(execution_context, setting)

    async def _target_binding_for_component(
        self,
        component_name: str,
        *,
        component_kind: typing.Literal['tool', 'command'],
        include_plugins: list[str] | None,
    ) -> InstallationBinding:
        runtime_handler = self._runtime_handler()
        for binding in await self._operation_bindings(include_plugins=include_plugins):
            with runtime_handler.installation_scope(binding):
                components = (
                    await runtime_handler.list_tools(include_plugins=include_plugins)
                    if component_kind == 'tool'
                    else await runtime_handler.list_commands(include_plugins=include_plugins)
                )
            for component in components:
                manifest = ComponentManifest.model_validate(component)
                if manifest.metadata.name == component_name:
                    return binding
        raise ValueError(f'Plugin {component_kind} {component_name!r} was not found in this Workspace')

    @usage.observe_install('mcp', 'market')
    async def _install_mcp_from_marketplace(
        self,
        execution_context: ExecutionContext,
        mcp_data: dict[str, Any],
        task_context: taskmgr.TaskContext | None = None,
    ):
        """Install an MCP server from marketplace data.

        Marketplace MCP records carry the runtime-ready ``mode`` and
        ``extra_args`` directly (the same shape LangBot stores in
        ``mcp_servers``), so they are used as-is rather than reconstructed.
        For ``stdio`` this preserves ``command``/``args``/``env``/``box``;
        for ``http``/``sse`` it preserves ``url``/``headers``/``timeout``/
        ``ssereadtimeout``.
        """
        mode = mcp_data.get('mode') or 'stdio'
        extra_args = mcp_data.get('extra_args') or {}
        # The MCP transport selection was simplified to two modes: 'stdio'
        # (local, Box-sandboxed) and 'remote' (the runtime auto-detects
        # Streamable HTTP vs. legacy SSE from the URL). Marketplace records may
        # still carry the older 'http'/'sse' modes — normalize them to 'remote'
        # so the installed server shows up correctly in the two-option UI. The
        # connection args (url/headers/timeout/ssereadtimeout) are preserved and
        # consumed by the auto-detecting remote transport regardless.
        if mode in ('http', 'sse'):
            mode = 'remote'
        # Marketplace records carry the rendered README markdown; persist it so
        # the detail page Docs tab works offline and without a marketplace round-trip.
        readme = mcp_data.get('readme') or ''
        # Use __ instead of / to avoid URL routing issues with slashes
        name = f'{mcp_data.get("author", "")}__{mcp_data.get("name", "")}'

        existing = await self.ap.mcp_service.get_mcp_server_by_name(execution_context, name)
        if existing is not None:
            self.ap.logger.info(f'MCP server {name} already exists, skipping installation')
            return

        # Community-published MCP servers carry ``${VAR}`` placeholders instead
        # of credentials (LANG-439). Install them disabled so nothing connects
        # with a placeholder; the WebUI asks for the values before enabling.
        required_inputs = mcp_data.get('required_inputs') or []
        server_data = {
            'name': name,
            'enable': not required_inputs,
            'mode': mode,
            'extra_args': extra_args,
            'readme': readme,
        }

        await self.ap.mcp_service.create_mcp_server(execution_context, server_data)

        self.ap.logger.info(f'Installed MCP server {name} from marketplace')

    async def _install_skill_from_zip(
        self,
        execution_context: ExecutionContext,
        file_bytes: bytes,
        filename: str,
        task_context: taskmgr.TaskContext | None = None,
    ):
        """Install a skill from marketplace ZIP data."""
        from ..api.http.service.skill import SkillService

        skill_service = SkillService(self.ap)

        self.ap.logger.info(f'Installing skill from marketplace ZIP ({len(file_bytes)} bytes)')

        # Install from ZIP using skill service
        token = usage.install_source.set(usage.install_source.get() or 'market')
        try:
            result = await skill_service.install_from_zip_upload(
                execution_context,
                file_bytes=file_bytes,
                filename=filename + '.zip',
            )
        finally:
            usage.install_source.reset(token)
        self.ap.logger.info(f'Skill installed successfully: {result}')

    def _build_plugin_startup_failure_message(
        self,
        plugin_author: str,
        plugin_name: str,
        task_context: taskmgr.TaskContext | None,
    ) -> str:
        dep_hint = ''
        if task_context is not None:
            current_dep = task_context.metadata.get('current_dep')
            if current_dep:
                dep_hint = f' Last dependency: {current_dep}.'

        return (
            f'Plugin {plugin_author}/{plugin_name} failed to start after installation. '
            f'Dependency installation or plugin initialization may have failed.{dep_hint} '
            f'Please check the plugin requirements and runtime logs.'
        )

    async def _wait_for_installed_plugin_ready(
        self,
        plugin_author: str | None,
        plugin_name: str | None,
        task_context: taskmgr.TaskContext | None,
        timeout: float = 30,
    ):
        """Wait until the installed plugin is registered by the runtime.

        The plugin runtime launches plugins asynchronously. If dependency installation
        fails, the plugin process exits before registration; without this check the
        install task can incorrectly finish successfully.
        """
        if not plugin_author or not plugin_name:
            return

        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                plugin = await self.get_plugin_info(plugin_author, plugin_name)
                if plugin is not None:
                    status = plugin.get('status')
                    if status == 'initialized':
                        return
            except Exception as e:
                last_error = e

            await asyncio.sleep(0.5)

        message = self._build_plugin_startup_failure_message(plugin_author, plugin_name, task_context)
        if last_error is not None:
            message = f'{message} Last runtime error: {last_error}'
        raise RuntimeError(message)

    async def _persist_installation_package(
        self,
        execution_context: ExecutionContext,
        *,
        plugin_author: str,
        plugin_name: str,
        install_source: PluginInstallSource,
        install_info: dict[str, Any],
        artifact_digest: str,
    ) -> tuple[InstallationBinding, _PluginInstallationSnapshot | None, bool]:
        safe_install_info = {
            key: value
            for key, value in install_info.items()
            if key not in {'plugin_file', 'plugin_file_key'}
            and key != '_artifact_storage'
            and isinstance(value, (str, int, float, bool, list, dict, type(None)))
        }
        safe_install_info['_artifact_storage'] = _PLUGIN_ARTIFACT_STORAGE_MARKER
        statement = (
            sqlalchemy.select(
                persistence_plugin.PluginSetting.installation_uuid,
                persistence_plugin.PluginSetting.runtime_revision,
                persistence_plugin.PluginSetting.artifact_digest,
                persistence_plugin.PluginSetting.install_source,
                persistence_plugin.PluginSetting.install_info,
                persistence_plugin.PluginSetting.enabled,
                persistence_plugin.PluginSetting.permission_grants,
                persistence_plugin.PluginSetting.permission_snapshot,
                persistence_plugin.PluginSetting.permission_declaration,
            )
            .where(persistence_plugin.PluginSetting.workspace_uuid == execution_context.workspace_uuid)
            .where(persistence_plugin.PluginSetting.plugin_author == plugin_author)
            .where(persistence_plugin.PluginSetting.plugin_name == plugin_name)
        )

        async def persist(execute):
            from ..api.application.plugin_permissions import read_declaration
            from ..api.application.plugin_capabilities import LEGACY_CAPABILITIES

            declaration = read_declaration(safe_install_info.get('_manifest', {}))
            result = await execute(statement)
            setting = result.first()
            if setting is None:
                installation_uuid = str(uuid.uuid4())
                runtime_revision = 1
                previous_snapshot = None
                previous_was_durable = False
                await execute(
                    sqlalchemy.insert(persistence_plugin.PluginSetting).values(
                        workspace_uuid=execution_context.workspace_uuid,
                        plugin_author=plugin_author,
                        plugin_name=plugin_name,
                        installation_uuid=installation_uuid,
                        artifact_digest=artifact_digest,
                        runtime_revision=runtime_revision,
                        install_source=install_source.value,
                        install_info=safe_install_info,
                        enabled=False,
                        permission_declaration=declaration,
                        permission_grants={},
                        permission_snapshot=None,
                        priority=0,
                        config={},
                    )
                )
            else:
                installation_uuid = setting.installation_uuid
                runtime_revision = setting.runtime_revision + 1
                previous_was_durable = (
                    isinstance(setting.install_info, dict)
                    and setting.install_info.get('_artifact_storage') == _PLUGIN_ARTIFACT_STORAGE_MARKER
                )
                previous_snapshot = _PluginInstallationSnapshot(
                    installation_uuid=setting.installation_uuid,
                    runtime_revision=setting.runtime_revision,
                    artifact_digest=setting.artifact_digest,
                    install_source=getattr(setting, 'install_source', install_source.value),
                    install_info=copy.deepcopy(setting.install_info),
                    enabled=setting.enabled,
                    permission_declaration=copy.deepcopy(setting.permission_declaration),
                    permission_grants=copy.deepcopy(setting.permission_grants),
                    permission_snapshot=copy.deepcopy(setting.permission_snapshot),
                    previous_was_durable=previous_was_durable,
                )
                legacy = {'workspace_operations': [], 'capabilities': sorted(LEGACY_CAPABILITIES)}
                grants = setting.permission_grants if setting.permission_grants is not None else legacy
                if declaration is not None:
                    enabled = setting.enabled
                    snapshot = setting.permission_snapshot
                elif setting.permission_declaration is None and setting.permission_snapshot is not None:
                    # A confirmed compatibility-mode installation upgraded to another
                    # compatibility-mode package keeps running with the full legacy
                    # grant set; no new permission surface is introduced.
                    enabled = setting.enabled
                    grants = legacy
                    snapshot = legacy
                else:
                    enabled, snapshot = False, None
                updated = await execute(
                    sqlalchemy.update(persistence_plugin.PluginSetting)
                    .where(persistence_plugin.PluginSetting.workspace_uuid == execution_context.workspace_uuid)
                    .where(persistence_plugin.PluginSetting.plugin_author == plugin_author)
                    .where(persistence_plugin.PluginSetting.plugin_name == plugin_name)
                    .where(persistence_plugin.PluginSetting.installation_uuid == installation_uuid)
                    .where(persistence_plugin.PluginSetting.runtime_revision == setting.runtime_revision)
                    .values(
                        artifact_digest=artifact_digest,
                        runtime_revision=runtime_revision,
                        install_source=install_source.value,
                        install_info=safe_install_info,
                        enabled=enabled,
                        permission_declaration=declaration,
                        permission_grants=grants,
                        permission_snapshot=snapshot,
                    )
                )
                if updated.rowcount != 1:
                    raise RuntimeError('Plugin installation changed concurrently')
            return (
                InstallationBinding(
                    instance_uuid=execution_context.instance_uuid,
                    workspace_uuid=execution_context.workspace_uuid,
                    placement_generation=execution_context.placement_generation,
                    installation_uuid=installation_uuid,
                    runtime_revision=runtime_revision,
                    artifact_digest=artifact_digest,
                ),
                previous_snapshot,
                previous_was_durable,
            )

        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        if callable(tenant_uow):
            async with tenant_uow(execution_context.workspace_uuid) as uow:
                return await persist(uow.execute)
        return await persist(self.ap.persistence_mgr.execute_async)

    async def _restore_installation_snapshot(
        self,
        execution_context: ExecutionContext,
        plugin_author: str,
        plugin_name: str,
        snapshot: _PluginInstallationSnapshot,
        runtime_revision: int,
    ) -> None:
        """Restore the durable setting after a failed plugin upgrade."""

        values = {
            'artifact_digest': snapshot.artifact_digest,
            'runtime_revision': runtime_revision,
            'install_source': snapshot.install_source,
            'install_info': copy.deepcopy(snapshot.install_info),
            'enabled': snapshot.enabled,
            'permission_declaration': copy.deepcopy(snapshot.permission_declaration),
            'permission_grants': copy.deepcopy(snapshot.permission_grants),
            'permission_snapshot': copy.deepcopy(snapshot.permission_snapshot),
        }

        async def restore(execute) -> None:
            updated = await execute(
                sqlalchemy.update(persistence_plugin.PluginSetting)
                .where(persistence_plugin.PluginSetting.workspace_uuid == execution_context.workspace_uuid)
                .where(persistence_plugin.PluginSetting.plugin_author == plugin_author)
                .where(persistence_plugin.PluginSetting.plugin_name == plugin_name)
                .where(persistence_plugin.PluginSetting.installation_uuid == snapshot.installation_uuid)
                .where(persistence_plugin.PluginSetting.runtime_revision == runtime_revision - 1)
                .values(**values)
            )
            if updated.rowcount != 1:
                raise RuntimeError('Plugin installation changed concurrently')

        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        if callable(tenant_uow):
            async with tenant_uow(execution_context.workspace_uuid) as uow:
                await restore(uow.execute)
        else:
            await restore(self.ap.persistence_mgr.execute_async)

    async def _rollback_failed_plugin_upgrade(
        self,
        execution_context: ExecutionContext,
        plugin_author: str,
        plugin_name: str,
        binding: InstallationBinding,
        previous_snapshot: _PluginInstallationSnapshot,
        artifact_digest: str,
        task_context: taskmgr.TaskContext | None,
    ) -> None:
        """Best-effort recovery of a durable installation after Runtime failure."""

        runtime_handler = self._runtime_handler()
        previous_bytes: bytes | None = None
        restored = False
        try:
            previous_bytes = await self._load_artifact_package(
                execution_context,
                previous_snapshot.artifact_digest,
            )
            if previous_bytes is None:
                raise RuntimeError(f'Previous plugin artifact {previous_snapshot.artifact_digest} is unavailable')
            await self._restore_installation_snapshot(
                execution_context,
                plugin_author,
                plugin_name,
                previous_snapshot,
                binding.runtime_revision + 1,
            )
            restored = True

            rollback_binding = InstallationBinding(
                instance_uuid=execution_context.instance_uuid,
                workspace_uuid=execution_context.workspace_uuid,
                placement_generation=execution_context.placement_generation,
                installation_uuid=previous_snapshot.installation_uuid,
                runtime_revision=binding.runtime_revision + 1,
                artifact_digest=previous_snapshot.artifact_digest,
            )
            rollback_desired = PluginInstallationDesiredState(
                binding=rollback_binding,
                enabled=previous_snapshot.enabled,
                execution_mode=execution_mode_for_persisted_installation(
                    artifact_digest=previous_snapshot.artifact_digest,
                    install_info=previous_snapshot.install_info,
                ),
            )
            async with self._state_lock:
                runtime_handler.unregister_installation_binding(binding)
                runtime_handler.register_installation_binding(
                    rollback_binding,
                    plugin_author=plugin_author,
                    plugin_name=plugin_name,
                )
                self._known_desired_states[rollback_binding.installation_uuid] = rollback_desired
                self._workspace_installations.setdefault(
                    rollback_binding.workspace_uuid,
                    set(),
                ).add(rollback_binding.installation_uuid)
                self._invalidate_workspace_caches(rollback_binding.workspace_uuid)

            await self._apply_desired_state(
                rollback_desired,
                artifact_package=previous_bytes,
            )
            if previous_snapshot.enabled:
                await self._wait_for_installed_plugin_ready(
                    plugin_author,
                    plugin_name,
                    task_context,
                    timeout=self._startup_timeout_for_execution_mode(rollback_desired.execution_mode),
                )
        except BaseException as rollback_error:
            try:
                async with self._state_lock:
                    self._known_desired_states.pop(binding.installation_uuid, None)
                    self._invalidate_workspace_caches(execution_context.workspace_uuid)
            except BaseException as state_cleanup_error:
                self.ap.logger.warning(
                    'Failed to clear in-memory plugin rollback state for %s/%s: %s',
                    plugin_author,
                    plugin_name,
                    state_cleanup_error,
                )
            self.ap.logger.warning(
                'Failed to restore plugin %s/%s after upgrade failure: %s',
                plugin_author,
                plugin_name,
                rollback_error,
            )
        finally:
            if restored and artifact_digest != previous_snapshot.artifact_digest:
                try:
                    await self._delete_artifact_if_unreferenced(execution_context, artifact_digest)
                except BaseException as cleanup_error:
                    self.ap.logger.warning(
                        'Failed to clean failed plugin artifact %s: %s',
                        artifact_digest,
                        cleanup_error,
                    )
            try:
                await self._refresh_runner_registry()
            except BaseException as refresh_error:
                self.ap.logger.warning(
                    'Failed to refresh plugin components after rollback: %s',
                    refresh_error,
                )

    async def _download_github_package(
        self,
        install_info: dict[str, Any],
        task_context: taskmgr.TaskContext | None,
    ) -> bytes:
        normalized = validate_github_plugin_install_info(install_info)
        owner = normalized['owner']
        repo = normalized['repo']
        release_tag = normalized['release_tag']

        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(60, connect=10),
            event_hooks=httpclient.httpx_response_limit_hooks(_GITHUB_PLUGIN_DOWNLOAD_MAX_BYTES),
        ) as client:
            asset_id: int | None = None
            if 'asset_id' in normalized:
                release_id = normalized['release_id']
                asset_id = normalized['asset_id']
                metadata_url = f'https://api.github.com/repos/{owner}/{repo}/releases/{release_id}'
                response = await client.get(
                    metadata_url,
                    headers={
                        'Accept': 'application/vnd.github+json',
                        'X-GitHub-Api-Version': '2022-11-28',
                        'User-Agent': 'LangBot-Plugin-Installer',
                    },
                )
                if response.status_code in _HTTP_REDIRECT_STATUSES:
                    raise ValueError('GitHub release metadata unexpectedly redirected')
                response.raise_for_status()
                release = await httpclient.parse_json_response(response)
                if not isinstance(release, dict):
                    raise ValueError('GitHub release metadata is invalid')
                if release.get('id') != release_id or str(release.get('tag_name') or '') != release_tag:
                    raise ValueError('GitHub release metadata does not match the requested release')
                assets = release.get('assets')
                if not isinstance(assets, list):
                    raise ValueError('GitHub release has no asset metadata')
                asset = next(
                    (
                        candidate
                        for candidate in assets
                        if isinstance(candidate, dict) and candidate.get('id') == asset_id
                    ),
                    None,
                )
                if asset is None:
                    raise ValueError('GitHub release asset does not belong to the requested release')
                declared_size = asset.get('size')
                if isinstance(declared_size, int) and declared_size > _GITHUB_PLUGIN_DOWNLOAD_MAX_BYTES:
                    raise ValueError('GitHub plugin package exceeds the 10 MiB download limit')
                if asset.get('state') not in {None, 'uploaded'}:
                    raise ValueError('GitHub release asset is not ready for download')
                asset_url = f'https://api.github.com/repos/{owner}/{repo}/releases/assets/{asset_id}'
            else:
                asset_url = normalized['asset_url']

            try:
                package = await self._read_github_asset(
                    client, asset_url, owner, repo, release_tag, asset_id, task_context
                )
            except httpx.HTTPError:
                from .github_mirror import GitHubSources, fetch, source_url
                from urllib.parse import quote

                sources = GitHubSources(self.ap)
                if not any(sources.prefixes):
                    raise
                if asset_id is None:
                    response = await client.get(
                        f'https://api.github.com/repos/{owner}/{repo}/releases/tags/{quote(release_tag, safe="")}'
                    )
                    response.raise_for_status()
                    release = await httpclient.parse_json_response(response)
                    asset = next(
                        (item for item in release.get('assets', []) if item.get('browser_download_url') == asset_url),
                        None,
                    )
                    if asset is None:
                        raise ValueError('GitHub release asset metadata not found')
                browser_url = validate_github_release_asset_url(
                    asset.get('browser_download_url'), owner=owner, repo=repo, release_tag=release_tag
                )
                for prefix, _, _ in await sources.ranked(owner, repo):
                    if not prefix:
                        continue
                    try:
                        package = await fetch(
                            client, source_url(prefix, browser_url), sources.hosts, _GITHUB_PLUGIN_DOWNLOAD_MAX_BYTES
                        )
                        self._verify_release_asset(package, asset)
                    except (httpx.HTTPError, ValueError):
                        continue
                    self.ap.logger.info(f'GitHub release asset downloaded from {urlparse(prefix).hostname}')
                    return package
                raise ValueError('No mirror returned the requested release asset')
            if asset_id is not None:
                self._verify_release_asset(package, asset)
            return package

    @staticmethod
    def _verify_release_asset(package, asset):
        if len(package) != asset.get('size'):
            raise ValueError('GitHub release asset size mismatch')
        digest = asset.get('digest')
        if digest and digest != 'sha256:' + hashlib.sha256(package).hexdigest():
            raise ValueError('GitHub release asset digest mismatch')

    async def _read_github_asset(self, client, asset_url, owner, repo, release_tag, asset_id, task_context):
        downloaded = 0
        chunks: list[bytes] = []
        start_time = time.time()
        current_url = asset_url
        if task_context is not None:
            task_context.set_current_action('downloading plugin package')
            task_context.metadata.update({'download_total': 0, 'download_current': 0, 'download_speed': 0})

        for redirect_count in range(_GITHUB_PLUGIN_DOWNLOAD_MAX_REDIRECTS + 1):
            self._validate_github_download_hop(
                current_url,
                owner=owner,
                repo=repo,
                release_tag=release_tag,
                asset_id=asset_id,
            )
            parsed = urlparse(current_url)
            request_headers = {
                'Accept-Encoding': 'identity',
                'User-Agent': 'LangBot-Plugin-Installer',
            }
            if (parsed.hostname or '').lower() == 'api.github.com':
                request_headers.update(
                    {
                        'Accept': 'application/octet-stream',
                        'X-GitHub-Api-Version': '2022-11-28',
                    }
                )

            async with client.stream('GET', current_url, headers=request_headers) as response:
                if response.status_code in _HTTP_REDIRECT_STATUSES:
                    location = response.headers.get('location')
                    if not location:
                        raise ValueError('GitHub release asset redirect is missing a location')
                    if redirect_count >= _GITHUB_PLUGIN_DOWNLOAD_MAX_REDIRECTS:
                        raise ValueError('GitHub release asset exceeded the redirect limit')
                    next_url = urljoin(current_url, location)
                    self._validate_github_download_hop(
                        next_url,
                        owner=owner,
                        repo=repo,
                        release_tag=release_tag,
                        asset_id=asset_id,
                    )
                    current_url = next_url
                    continue

                response.raise_for_status()
                content_length_header = response.headers.get('content-length')
                try:
                    content_length = int(content_length_header) if content_length_header is not None else 0
                except ValueError as exc:
                    raise ValueError('GitHub release asset has an invalid content length') from exc
                if content_length < 0:
                    raise ValueError('GitHub release asset has an invalid content length')
                if content_length > _GITHUB_PLUGIN_DOWNLOAD_MAX_BYTES:
                    raise ValueError('GitHub plugin package exceeds the 10 MiB download limit')
                if task_context is not None:
                    task_context.metadata['download_total'] = content_length

                async for chunk in response.aiter_bytes(chunk_size=8192):
                    downloaded += len(chunk)
                    if downloaded > _GITHUB_PLUGIN_DOWNLOAD_MAX_BYTES:
                        raise ValueError('GitHub plugin package exceeds the 10 MiB download limit')
                    chunks.append(chunk)
                    if task_context is not None:
                        elapsed = time.time() - start_time
                        task_context.metadata.update(
                            {
                                'download_current': downloaded,
                                'download_speed': downloaded / elapsed if elapsed > 0 else 0,
                            }
                        )
                return b''.join(chunks)

        raise ValueError('GitHub release asset exceeded the redirect limit')

    @staticmethod
    def _validate_github_download_hop(
        url: str,
        *,
        owner: str,
        repo: str,
        release_tag: str,
        asset_id: int | None,
    ) -> None:
        """Reject redirects away from the small set of GitHub asset hosts."""

        parsed = urlparse(str(url or '').strip())
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError('GitHub release asset URL has an invalid port') from exc
        hostname = (parsed.hostname or '').lower()
        if (
            parsed.scheme != 'https'
            or hostname not in _GITHUB_ASSET_HOSTS
            or parsed.username is not None
            or parsed.password is not None
            or port not in {None, 443}
            or parsed.fragment
        ):
            raise ValueError('GitHub release asset redirected to an untrusted host')
        if hostname == 'api.github.com':
            expected_path = f'/repos/{owner}/{repo}/releases/assets/{asset_id}'
            if asset_id is None or parsed.path != expected_path or parsed.query:
                raise ValueError('GitHub release asset API URL is not trusted')
        elif hostname == 'github.com':
            validate_github_release_asset_url(
                url,
                owner=owner,
                repo=repo,
                release_tag=release_tag,
            )
        elif not parsed.path or parsed.path == '/':
            raise ValueError('GitHub release asset redirect has no object path')

    async def _download_marketplace_package(
        self,
        execution_context: ExecutionContext,
        plugin_author: str,
        plugin_name: str,
        task_context: taskmgr.TaskContext | None,
        version: str | None = None,
    ) -> tuple[bytes | None, str | None]:
        """Return a plugin package, or install an MCP/skill and return none."""

        space_url = self.ap.instance_config.data.get('space', {}).get('url', 'https://space.langbot.app').rstrip('/')
        async with httpx.AsyncClient(
            trust_env=True,
            timeout=15,
            event_hooks=httpclient.httpx_response_limit_hooks(_MARKETPLACE_PLUGIN_DOWNLOAD_MAX_BYTES),
        ) as client:
            if version is not None:
                if (
                    not isinstance(version, str)
                    or not version
                    or any(
                        c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._+-' for c in version
                    )
                ):
                    raise ValueError('Invalid plugin version')
                _status, package = await _marketplace_get(
                    client,
                    f'{space_url}/api/v1/marketplace/plugins/download/{plugin_author}/{plugin_name}/{version}',
                    max_bytes=_MARKETPLACE_PLUGIN_DOWNLOAD_MAX_BYTES,
                    task_context=task_context,
                )
                return package, version

            mcp_status, mcp_body = await _marketplace_get(
                client,
                f'{space_url}/api/v1/marketplace/mcps/{plugin_author}/{plugin_name}',
                max_bytes=_MARKETPLACE_METADATA_MAX_BYTES,
                allow_not_found=True,
            )
            if mcp_status == 200:
                usage.install_source.set('market')
                mcp_payload = _decode_json_object(mcp_body, subject='Marketplace MCP metadata')
                mcp_data = mcp_payload.get('data', {}).get('mcp', {})
                if not isinstance(mcp_data, dict):
                    raise ValueError(f'MCP {plugin_author}/{plugin_name} metadata is invalid')
                if not mcp_data.get('mode'):
                    raise ValueError(f'MCP {plugin_author}/{plugin_name} has no mode')
                await self._install_mcp_from_marketplace(execution_context, mcp_data, task_context)
                try:
                    async with client.stream(
                        'POST',
                        f'{space_url}/api/v1/marketplace/mcps/{plugin_author}/{plugin_name}/install',
                    ):
                        pass
                except Exception as report_err:
                    self.ap.logger.debug(f'Failed to report MCP install: {report_err}')
                return None, None

            skill_status, _skill_body = await _marketplace_get(
                client,
                f'{space_url}/api/v1/marketplace/skills/{plugin_author}/{plugin_name}',
                max_bytes=_MARKETPLACE_METADATA_MAX_BYTES,
                allow_not_found=True,
            )
            if skill_status == 200:
                try:
                    skill_data = _decode_json_object(_skill_body, subject='Marketplace skill metadata')
                    source = skill_data.get('data', {}).get('skill', {}).get('source')
                except Exception:
                    source = None
                source = 'community' if source == 'community' else 'market'
                usage.install_source.set(source)
                try:
                    _download_status, skill_package = await _marketplace_get(
                        client,
                        f'{space_url}/api/v1/marketplace/skills/download/{plugin_author}/{plugin_name}',
                        max_bytes=_MARKETPLACE_SKILL_DOWNLOAD_MAX_BYTES,
                    )
                except Exception:
                    usage.inc(
                        self.ap,
                        execution_context.workspace_uuid,
                        'ugc.install',
                        type='skill',
                        source=source,
                        outcome='failed',
                        unfilled='no',
                    )
                    usage.install_failed(self.ap, execution_context.workspace_uuid, 'skill', source)
                    raise
                await self._install_skill_from_zip(
                    execution_context,
                    skill_package,
                    f'{plugin_author}-{plugin_name}',
                    task_context,
                )
                return None, None

            detail_url = f'{space_url}/api/v1/marketplace/plugins/{plugin_author}/{plugin_name}'
            _, body = await _marketplace_get(client, detail_url, max_bytes=_MARKETPLACE_METADATA_MAX_BYTES)
            detail = _decode_json_object(body, subject='Marketplace plugin detail').get('data', {}).get('plugin', {})
            versions = []
            if 'compatible_version' not in detail:
                _, versions_body = await _marketplace_get(
                    client, f'{detail_url}/versions', max_bytes=_MARKETPLACE_METADATA_MAX_BYTES
                )
                versions = (
                    _decode_json_object(versions_body, subject='Marketplace plugin versions')
                    .get('data', {})
                    .get('versions', [])
                )
            version = _select_marketplace_plugin_version(
                versions,
                detail=detail,
                requested_version=None,
                plugin_author=plugin_author,
                plugin_name=plugin_name,
            )
            _download_status, plugin_package = await _marketplace_get(
                client,
                f'{space_url}/api/v1/marketplace/plugins/download/{plugin_author}/{plugin_name}/{version}',
                max_bytes=_MARKETPLACE_PLUGIN_DOWNLOAD_MAX_BYTES,
                task_context=task_context,
            )
            return plugin_package, version

    def _admit_plugin_archive(
        self,
        file_bytes: bytes,
        install_info: dict[str, Any],
    ) -> tuple[dict[str, Any], VerifiedArchiveCertificate]:
        """Verify and admit one archive before it can reach durable storage or Runtime."""

        certification_config = self.ap.instance_config.data.get('plugin', {}).get('certification', {})
        if not isinstance(certification_config, dict):
            raise ValueError('plugin.certification must be a mapping')
        verified = verify_plugin_archive_certificate(
            file_bytes,
            trusted_public_keys=certification_config.get('trusted_public_keys', {}),
        )
        facts = PluginCertificationFacts(
            installation_uuid='pending-installation',
            artifact_digest=verified.normalized_digest,
            certificate=verified.certificate,
        )
        decision = decide_plugin_admission(
            deployment=getattr(getattr(self.ap, 'deployment', None), 'mode', 'oss'),
            facts=facts,
            administrator_force=install_info.get('administrator_force') is True,
        )
        if decision.disposition not in {
            AdmissionDisposition.DEDICATED_ALLOWED,
            AdmissionDisposition.SHARED_ELIGIBLE,
        }:
            raise ValueError(decision.code.value)
        certification_info = {
            'artifact_digest': hashlib.sha256(file_bytes).hexdigest(),
            'normalized_digest': facts.artifact_digest,
            'verification': facts.certificate.verification.value,
            'certificate_runtime_profile': facts.certificate.runtime_profile,
            'certificate_component_model': facts.certificate.component_model,
            'certificate_id': facts.certificate.certificate_id,
            'runtime_profile': decision.runtime_profile,
            'admission_code': decision.code.value,
        }
        return {**install_info, '_certification': certification_info}, verified

    async def install_plugin(
        self,
        install_source: PluginInstallSource,
        install_info: dict[str, Any],
        task_context: taskmgr.TaskContext | None = None,
    ) -> None:
        outcome = 'failed'
        token = usage.install_source.set(None)
        try:
            await self._install_plugin(install_source, install_info, task_context)
            outcome = 'ok'
        finally:
            try:
                context = self._execution_context.get()
                if usage.install_source.get() is None:
                    source = 'market' if install_source.value == 'marketplace' else install_source.value
                    usage.inc(
                        self.ap,
                        getattr(context, 'workspace_uuid', None),
                        'ugc.install',
                        type='plugin',
                        source=source,
                        outcome=outcome,
                        unfilled='no',
                    )
                    if outcome == 'failed':
                        usage.install_failed(self.ap, getattr(context, 'workspace_uuid', None), 'plugin', source)
            except Exception:
                pass
            finally:
                usage.install_source.reset(token)

    async def _install_plugin(
        self,
        install_source: PluginInstallSource,
        install_info: dict[str, Any],
        task_context: taskmgr.TaskContext | None = None,
    ) -> None:
        runtime_handler = self._runtime_handler()
        execution_context = await self._current_execution_context()
        plugin_author = str(install_info.get('plugin_author') or '')
        plugin_name = str(install_info.get('plugin_name') or '')
        file_bytes: bytes | None

        if task_context is not None:
            # Reset the per-install counters so re-installing the same plugin
            # cannot inherit stale progress metadata from a previous task.
            task_context.set_current_action('preparing plugin install')
            task_context.metadata.update(
                {
                    'download_total': 0,
                    'download_current': 0,
                    'download_speed': 0,
                }
            )

        if install_source == PluginInstallSource.MARKETPLACE:
            if task_context is not None:
                task_context.set_current_action('downloading plugin package')
                task_context.metadata['progress_percent'] = 15
            version_options = {'version': install_info['plugin_version']} if install_info.get('plugin_version') else {}
            file_bytes, version = await self._download_marketplace_package(
                execution_context,
                plugin_author,
                plugin_name,
                task_context,
                **version_options,
            )
            if file_bytes is None:
                return
            install_info = {**install_info, 'plugin_version': version}
        elif install_source == PluginInstallSource.LOCAL:
            candidate = install_info.get('plugin_file')
            if not isinstance(candidate, bytes):
                raise ValueError('Local plugin package is missing')
            file_bytes = candidate
        elif install_source == PluginInstallSource.GITHUB:
            install_info = validate_github_plugin_install_info(install_info)
            if install_info.get('source_type') == 'branch':
                from .github_mirror import GitHubSources

                file_bytes = await GitHubSources(self.ap).branch_package(install_info)
            else:
                file_bytes = await self._download_github_package(install_info, task_context)
        else:
            raise ValueError(f'Unsupported plugin install source: {install_source.value}')

        if task_context is not None:
            task_context.set_current_action('validating plugin package')
            task_context.metadata['progress_percent'] = 32
        install_info, verified_certificate = await asyncio.to_thread(
            self._admit_plugin_archive,
            file_bytes,
            install_info,
        )
        manifest_author, manifest_name = await asyncio.to_thread(
            self._inspect_plugin_package,
            file_bytes,
            task_context,
        )
        if not manifest_author or not manifest_name:
            raise ValueError('Plugin package manifest identity is missing')
        if plugin_author and plugin_author != manifest_author:
            raise ValueError('Plugin package author does not match the requested plugin')
        if plugin_name and plugin_name != manifest_name:
            raise ValueError('Plugin package name does not match the requested plugin')
        plugin_author, plugin_name = manifest_author, manifest_name
        if (plugin_author, plugin_name) == persistence_plugin.GENERAL_PARSERS:
            raise ValueError('GeneralParsers is now built into LangRAG')
        manifest, _, _ = await asyncio.to_thread(
            inspect_plugin_archive_metadata,
            file_bytes,
            require_manifest=True,
        )
        status = compatibility(manifest)
        if status['status'] in {'invalid', 'incompatible'} and install_info.get('allow_incompatible') is not True:
            raise incompatible_package(status)
        from ..api.application.plugin_permissions import read_declaration, expand_declaration

        expand_declaration(self.ap, read_declaration(manifest))
        if read_declaration(manifest) is None:
            from ..api.application.plugin_permissions import warn_compatibility

            await warn_compatibility(self.ap, execution_context.workspace_uuid, f'{plugin_author}/{plugin_name}')
        install_info = {**install_info, '_manifest': manifest}
        if task_context is not None:
            task_context.metadata['plugin_name'] = f'{plugin_author}/{plugin_name}'
            task_context.set_current_action('preparing plugin installation')
            task_context.metadata['progress_percent'] = 45

        if task_context is not None:
            task_context.set_current_action('storing plugin package')
        artifact_digest = hashlib.sha256(file_bytes).hexdigest()
        await self._store_artifact_package(execution_context, artifact_digest, file_bytes)
        if task_context is not None:
            task_context.set_current_action('persisting the installation')
        binding: InstallationBinding | None = None
        previous_snapshot: _PluginInstallationSnapshot | None = None
        previous_was_durable = False
        pending_permission_confirmation = False
        try:
            # Persist and publish the new desired generation under the same
            # gate used by request-time reconciliation. The guard below also
            # covers every interruption between the durable commit and Runtime
            # acceptance.
            async with self._state_lock:
                binding, previous_snapshot, previous_was_durable = await self._persist_installation_package(
                    execution_context,
                    plugin_author=plugin_author,
                    plugin_name=plugin_name,
                    install_source=install_source,
                    install_info=install_info,
                    artifact_digest=artifact_digest,
                )
                _, permission_setting = await self._setting_for_plugin(plugin_author, plugin_name)
                desired = PluginInstallationDesiredState(
                    binding=binding,
                    enabled=permission_setting.enabled,
                    execution_mode=execution_mode_for_persisted_installation(
                        artifact_digest=artifact_digest,
                        install_info=install_info,
                    ),
                )
                runtime_handler.register_installation_binding(
                    binding,
                    plugin_author=plugin_author,
                    plugin_name=plugin_name,
                )
                self._known_desired_states[binding.installation_uuid] = desired
                self._workspace_installations.setdefault(binding.workspace_uuid, set()).add(binding.installation_uuid)
                self._invalidate_workspace_caches(binding.workspace_uuid)

            certification_facts = verified_certificate.for_installation(binding.installation_uuid)
            if certification_facts.artifact_digest != install_info['_certification']['normalized_digest']:
                raise RuntimeError('Plugin certification digest changed before Runtime apply')
            if not previous_was_durable and self.runtime_profile == 'oss_dev':
                bridge = self._legacy_oss_bridge_binding(execution_context)
                try:
                    with runtime_handler.installation_scope(bridge):
                        async for _ in runtime_handler.delete_plugin(plugin_author, plugin_name):
                            pass
                except Exception as exc:
                    self.ap.logger.debug(f'Legacy OSS plugin cleanup skipped: {exc}')
            if task_context is not None:
                operation = task_context.metadata.get('operation')
                task_context.set_current_action(
                    'applying plugin update' if operation == 'upgrade' else 'installing or starting plugin'
                )
                task_context.metadata['progress_percent'] = 62
            await self._apply_desired_state(
                desired,
                artifact_package=file_bytes,
            )
            if not desired.enabled:
                pending_permission_confirmation = True
            else:
                if task_context is not None:
                    task_context.set_current_action('waiting for plugin initialization')
                    task_context.metadata['progress_percent'] = 84
                await self._wait_for_installed_plugin_ready(
                    plugin_author,
                    plugin_name,
                    task_context,
                    timeout=self._startup_timeout_for_execution_mode(desired.execution_mode),
                )
        except BaseException:
            if (
                binding is not None
                and previous_snapshot is not None
                and previous_was_durable
                and previous_snapshot.artifact_digest
                and previous_snapshot.artifact_digest != artifact_digest
            ):
                await self._rollback_failed_plugin_upgrade(
                    execution_context,
                    plugin_author,
                    plugin_name,
                    binding,
                    previous_snapshot,
                    artifact_digest,
                    task_context,
                )
                raise
            async with self._state_lock:
                if binding is not None:
                    self._known_desired_states.pop(binding.installation_uuid, None)
                self._invalidate_workspace_caches(execution_context.workspace_uuid)
            if binding is None:
                await self._delete_artifact_if_unreferenced(execution_context, artifact_digest)
            raise
        if pending_permission_confirmation:
            if (
                previous_snapshot is not None
                and previous_snapshot.artifact_digest
                and previous_snapshot.artifact_digest != artifact_digest
            ):
                await self._delete_artifact_if_unreferenced(
                    execution_context,
                    previous_snapshot.artifact_digest,
                )
            if task_context is not None:
                task_context.metadata['pending_permission_confirmation'] = True
            return
        if (
            previous_snapshot is not None
            and previous_snapshot.artifact_digest
            and previous_snapshot.artifact_digest != artifact_digest
        ):
            await self._delete_artifact_if_unreferenced(execution_context, previous_snapshot.artifact_digest)
        if task_context is not None:
            task_context.set_current_action('refreshing plugin components')
            task_context.metadata['progress_percent'] = 95
        await self._refresh_runner_registry()
        if task_context is not None:
            operation = task_context.metadata.get('operation')
            task_context.set_current_action('plugin updated' if operation == 'upgrade' else 'plugin installed')
            task_context.metadata['progress_percent'] = 100

    async def upgrade_plugin(
        self,
        plugin_author: str,
        plugin_name: str,
        task_context: taskmgr.TaskContext | None = None,
    ) -> dict[str, Any]:
        _execution_context, setting = await self._setting_for_plugin(plugin_author, plugin_name)
        if setting.install_source != PluginInstallSource.MARKETPLACE.value:
            raise ValueError(f'Plugin {plugin_author}/{plugin_name} is not installed from marketplace')
        if task_context is not None:
            task_context.metadata.update(
                {
                    'plugin_name': f'{plugin_author}/{plugin_name}',
                    'install_source': 'marketplace',
                    'operation': 'upgrade',
                    'progress_percent': 3,
                }
            )
            task_context.set_current_action('checking for latest version')
        await self.install_plugin(
            PluginInstallSource.MARKETPLACE,
            {'plugin_author': plugin_author, 'plugin_name': plugin_name},
            task_context=task_context,
        )
        return {}

    async def delete_plugin(
        self,
        plugin_author: str,
        plugin_name: str,
        delete_data: bool = False,
        task_context: taskmgr.TaskContext | None = None,
    ) -> dict[str, Any]:
        runtime_handler = self._runtime_handler()
        execution_context, setting = await self._setting_for_plugin(plugin_author, plugin_name)
        binding = self._binding_from_setting(execution_context, setting)
        self._invalidate_workspace_caches(execution_context.workspace_uuid)
        is_legacy_oss = self.runtime_profile == 'oss_dev' and (
            not isinstance(setting.install_info, dict)
            or setting.install_info.get('_artifact_storage') != _PLUGIN_ARTIFACT_STORAGE_MARKER
        )
        if is_legacy_oss:
            bridge = self._legacy_oss_bridge_binding(execution_context)
            with runtime_handler.installation_scope(bridge):
                async for _ in runtime_handler.delete_plugin(plugin_author, plugin_name):
                    pass

        async with self._state_lock:
            await runtime_handler.remove_plugin_installation(binding)
            async with self.ap.persistence_mgr.tenant_uow(binding.workspace_uuid) as uow:
                # Never let a slow removal delete a new installation with the same name.
                model = persistence_plugin.PluginSetting
                removed = await uow.execute(
                    sqlalchemy.delete(model)
                    .where(
                        model.workspace_uuid == binding.workspace_uuid,
                        model.plugin_author == plugin_author,
                        model.plugin_name == plugin_name,
                        model.installation_uuid == binding.installation_uuid,
                        model.runtime_revision == binding.runtime_revision,
                        model.artifact_digest == binding.artifact_digest,
                    )
                    .returning(model.installation_uuid)
                )
                if removed.scalar_one_or_none() is None:
                    raise RuntimeError('Plugin installation changed during removal')
                await self.ap.schedule_service.archive_plugin_tasks(uow, execution_context, binding.installation_uuid)
                await self._delete_artifact_if_unreferenced(
                    execution_context, binding.artifact_digest, execute=uow.execute
                )
                if delete_data:
                    await uow.execute(
                        sqlalchemy.delete(persistence_bstorage.BinaryStorage)
                        .where(persistence_bstorage.BinaryStorage.workspace_uuid == execution_context.workspace_uuid)
                        .where(persistence_bstorage.BinaryStorage.owner_type == 'plugin')
                        .where(persistence_bstorage.BinaryStorage.owner == f'{plugin_author}/{plugin_name}')
                    )
            runtime_handler.unregister_installation_binding(binding)
            self._known_desired_states.pop(binding.installation_uuid, None)
            workspace_installations = self._workspace_installations.get(binding.workspace_uuid)
            if workspace_installations is not None:
                workspace_installations.discard(binding.installation_uuid)
                if not workspace_installations:
                    self._workspace_installations.pop(binding.workspace_uuid, None)
            self._invalidate_workspace_caches(execution_context.workspace_uuid)
        if task_context is not None:
            task_context.set_current_action('plugin removed')
        await self._refresh_runner_registry()
        return {}

    async def list_plugins(self, component_kinds: list[str] | None = None) -> list[dict[str, Any]]:
        """List plugins, optionally filtered by component kinds.

        Args:
            component_kinds: Optional list of component kinds to filter by.
                           If provided, only plugins that contain at least one
                           component of the specified kinds will be returned.
                           E.g., ['Command', 'EventListener', 'Tool'] for pipeline-related plugins.
        """
        if not self.is_enable_plugin:
            return []

        plugins: list[dict[str, Any]] = []
        seen_plugin_ids: set[str] = set()
        if self._runtime_available():
            runtime_handler = self._runtime_handler()
            for binding in await self._operation_bindings():
                with runtime_handler.installation_scope(binding):
                    scoped_plugins = await runtime_handler.list_plugins()
                for plugin in scoped_plugins:
                    metadata = plugin.get('manifest', {}).get('manifest', {}).get('metadata', {})
                    plugin_id = f'{metadata.get("author", "")}/{metadata.get("name", "")}'
                    if plugin_id not in seen_plugin_ids:
                        seen_plugin_ids.add(plugin_id)
                        plugins.append(plugin)

        execution_context = await self._current_execution_context()
        settings = await self._load_workspace_settings(execution_context)
        settings_by_plugin_id = {f'{setting.plugin_author}/{setting.plugin_name}': setting for setting in settings}
        for setting in settings:
            plugin_id = f'{setting.plugin_author}/{setting.plugin_name}'
            if plugin_id not in seen_plugin_ids and (
                getattr(setting, 'tombstoned_at', None)
                or (not setting.enabled and (setting.install_info or {}).get('_manifest'))
            ):
                plugins.append(self._pending_plugin_info(setting))
                seen_plugin_ids.add(plugin_id)
        from ..api.application.plugin_permissions import permission_status

        plugins_by_id = {}
        for plugin in plugins:
            plugin.setdefault('tombstone', None)
            metadata = plugin.get('manifest', {}).get('manifest', {}).get('metadata', {})
            plugin_id = f'{metadata.get("author", "")}/{metadata.get("name", "")}'
            plugins_by_id[plugin_id] = plugin
        for plugin_id, setting in settings_by_plugin_id.items():
            plugin = plugins_by_id.get(plugin_id)
            if plugin is not None:
                plugin['permission_status'] = permission_status(self.ap, setting)
                self._apply_setting_install_source(plugin, setting)

        # Filter plugins by component kinds if specified
        if component_kinds is not None:
            filtered_plugins = []
            for plugin in plugins:
                components = plugin.get('components', [])
                has_matching_component = False
                for component in components:
                    component_kind = component.get('manifest', {}).get('manifest', {}).get('kind', '')
                    if component_kind in component_kinds:
                        has_matching_component = True
                        break
                if has_matching_component:
                    filtered_plugins.append(plugin)
            plugins = filtered_plugins

        # Sort plugins: debug plugins first, then by installation time (newest first)
        # Get installation timestamps from database in a single query
        plugin_timestamps = {}

        if plugins:
            for setting in settings:
                plugin_timestamps[f'{setting.plugin_author}/{setting.plugin_name}'] = setting.created_at

        # Sort: debug plugins first (descending), then by created_at (descending)
        def sort_key(plugin):
            author = plugin.get('manifest', {}).get('manifest', {}).get('metadata', {}).get('author', '')
            name = plugin.get('manifest', {}).get('manifest', {}).get('metadata', {}).get('name', '')
            plugin_id = f'{author}/{name}'

            is_debug = plugin.get('debug', False)
            created_at = plugin_timestamps.get(plugin_id)

            # Return tuple: (not is_debug, -timestamp)
            # not is_debug: False (0) for debug plugins, True (1) for non-debug
            # -timestamp: to sort newest first (will be None for plugins without timestamp)
            timestamp_value = -created_at.timestamp() if created_at else 0
            return (not is_debug, timestamp_value)

        plugins.sort(key=sort_key)

        for plugin in plugins:
            plugin['compatibility'] = compatibility(plugin['manifest']['manifest'])
        return plugins

    async def _debug_plugin_binding(
        self,
        author: str,
        plugin_name: str,
    ) -> InstallationBinding | None:
        """Locate a debug-connected (non-installed) plugin in this Workspace.

        Debug plugins are not persisted as settings, so they are only reachable
        through the OSS compatibility bridge binding. Returns ``None`` when the
        identity is not present on that bridge, so the caller can distinguish a
        genuinely unknown plugin from a permission error.
        """

        if self.runtime_profile != 'oss_dev':
            return None
        execution_context = await self._current_execution_context()
        runtime_handler = self._runtime_handler()
        binding = self._legacy_oss_bridge_binding(execution_context)
        with runtime_handler.installation_scope(binding):
            info = await runtime_handler.get_plugin_info(author, plugin_name)
        if not isinstance(info, dict) or not info.get('manifest'):
            return None
        return binding

    async def _plugin_operation_binding(
        self,
        author: str,
        plugin_name: str,
    ) -> InstallationBinding:
        """Resolve the binding that owns a plugin, installed or debug-connected."""

        try:
            return await self._target_binding(author, plugin_name, require_enabled=False)
        except ValueError as exc:
            if str(exc) == f'Plugin {author}/{plugin_name} is not installed in this Workspace':
                binding = await self._debug_plugin_binding(author, plugin_name)
                if binding is not None:
                    return binding
            raise

    async def get_debug_plugin_info(
        self,
        author: str,
        plugin_name: str,
    ) -> dict[str, Any] | None:
        """Return a debug-connected plugin's info without touching installs.

        This is an additive read used only by the "upload to Space" surface; the
        installed-plugin lookup in :meth:`get_plugin_info` is left unchanged.
        """

        binding = await self._debug_plugin_binding(author, plugin_name)
        if binding is None:
            return None
        runtime_handler = self._runtime_handler()
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.get_plugin_info(author, plugin_name)

    async def get_plugin_info(self, author: str, plugin_name: str) -> dict[str, Any] | None:
        try:
            _, setting = await self._setting_for_plugin(author, plugin_name)
            if not setting.enabled or getattr(setting, 'tombstoned_at', None):
                info = self._pending_plugin_info(setting)
                info['compatibility'] = compatibility(info['manifest']['manifest'])
                from ..api.application.plugin_permissions import permission_status

                info['permission_status'] = permission_status(self.ap, setting)
                return info
            binding = await self._target_binding(author, plugin_name)
        except ValueError as exc:
            if str(exc) == f'Plugin {author}/{plugin_name} is not installed in this Workspace':
                return None
            raise
        runtime_handler = self._runtime_handler()
        with runtime_handler.installation_scope(binding):
            info = await runtime_handler.get_plugin_info(author, plugin_name)
        if info is None:
            # A configuration write starts a new worker asynchronously. Its
            # container can be absent even though the installation still exists.
            # Re-read the scoped row so an overlapping uninstall stays missing.
            try:
                _, setting = await self._setting_for_plugin(author, plugin_name)
            except PluginNotInstalledError:
                return None
            if not (setting.install_info or {}).get('_manifest'):
                return None
            info = self._pending_plugin_info(setting)
            if setting.enabled and not getattr(setting, 'tombstoned_at', None):
                info.update(enabled=True, status='unmounted')
        from ..api.application.plugin_permissions import permission_status

        info['permission_status'] = permission_status(self.ap, setting)
        self._apply_setting_install_source(info, setting)
        info['compatibility'] = compatibility(info['manifest']['manifest'])
        return info

    @staticmethod
    def _apply_setting_install_source(info: dict[str, Any], setting) -> None:
        """Report the install source recorded by Core, not the runtime echo.

        Shared runtime slots build their container inside the plugin process,
        which never learns the install source, so Cloud reported an empty
        ``install_source``. The WebUI keys marketplace update detection and
        the source badge on that field. Debug connections keep their own
        source. Internal ``_``-prefixed install_info keys stay private.
        """

        if info.get('debug') or not setting.install_source:
            return
        info['install_source'] = setting.install_source
        info['install_info'] = {
            key: value for key, value in (setting.install_info or {}).items() if not str(key).startswith('_')
        }

    @staticmethod
    def _pending_plugin_info(setting) -> dict[str, Any]:
        manifest = (setting.install_info or {}).get('_manifest') or {
            'metadata': {'author': setting.plugin_author, 'name': setting.plugin_name}
        }
        timestamp = getattr(setting, 'tombstoned_at', None)
        return {
            'manifest': {
                'manifest': manifest,
                'owner': f'{setting.plugin_author}/{setting.plugin_name}',
                'rel_path': 'manifest.yaml',
            },
            'enabled': setting.enabled if timestamp else False,
            'debug': False,
            'priority': setting.priority,
            'plugin_config': setting.config,
            'components': [],
            'status': 'tombstoned' if timestamp else 'pending_confirmation',
            'tombstone': {
                'tombstoned_at': timestamp.isoformat() + 'Z',
                'reason': setting.tombstone_reason,
                'idle_days': setting.tombstone_idle_days,
            }
            if timestamp
            else None,
            'install_source': setting.install_source,
            'install_info': {},
        }

    async def activate_permission_installation(self, context, setting) -> None:
        if getattr(setting, 'tombstoned_at', None) or persistence_plugin.is_retired_parser(setting):
            return
        execution = await self.require_workspace_context(context)
        if (
            self.runtime_profile == 'oss_dev'
            and (setting.install_info or {}).get('_artifact_storage') != _PLUGIN_ARTIFACT_STORAGE_MARKER
        ):
            runtime_handler = self._runtime_handler()
            self._invalidate_workspace_caches(execution.workspace_uuid)
            with runtime_handler.installation_scope(self._legacy_oss_bridge_binding(execution)):
                await runtime_handler.set_plugin_config(setting.plugin_author, setting.plugin_name, setting.config)
            self._invalidate_workspace_caches(execution.workspace_uuid)
            return
        binding = self._binding_from_setting(execution, setting)
        desired = PluginInstallationDesiredState(
            binding=binding,
            enabled=True,
            execution_mode=self._execution_mode_from_setting(setting),
        )
        # The permission row is committed by the application service before
        # this Runtime update. Force any request-local snapshot to reread it.
        self._invalidate_workspace_caches(execution.workspace_uuid)
        async with self._state_lock:
            self._runtime_handler().register_installation_binding(
                binding,
                plugin_author=setting.plugin_author,
                plugin_name=setting.plugin_name,
            )
            await self._apply_desired_state(desired)
            self._known_desired_states[binding.installation_uuid] = desired
            self._invalidate_workspace_caches(execution.workspace_uuid)
        await self._refresh_runner_registry()

    async def set_plugin_config(
        self, plugin_author: str, plugin_name: str, config: dict[str, Any], *, expected_revision: str | None = None
    ) -> dict[str, Any]:
        runtime_handler = self._runtime_handler()
        execution_context, setting = await self._setting_for_plugin(plugin_author, plugin_name)
        if expected_revision is not None and expected_revision != persistence_plugin.config_revision(
            setting.installation_uuid, setting.runtime_revision
        ):
            raise PluginConfigConflict('Plugin configuration changed concurrently')
        install_info = setting.install_info if isinstance(setting.install_info, dict) else {}
        config = coerce_plugin_config(config, install_info.get('_manifest'))
        next_revision = setting.runtime_revision + 1
        receipt = (
            {'revision': persistence_plugin.config_revision(setting.installation_uuid, next_revision)}
            if expected_revision is not None
            else {}
        )
        statement = (
            sqlalchemy.update(persistence_plugin.PluginSetting)
            .where(persistence_plugin.PluginSetting.workspace_uuid == execution_context.workspace_uuid)
            .where(persistence_plugin.PluginSetting.plugin_author == plugin_author)
            .where(persistence_plugin.PluginSetting.plugin_name == plugin_name)
            .where(persistence_plugin.PluginSetting.installation_uuid == setting.installation_uuid)
            .where(persistence_plugin.PluginSetting.runtime_revision == setting.runtime_revision)
            .values(config=config, runtime_revision=next_revision)
        )
        # Workspace sync reads the durable snapshot and registers its bindings
        # under this gate. Do not let it publish a stale binding across a save.
        # Keep the SQL revision predicate for other Core instances.
        async with self._state_lock:
            tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
            if callable(tenant_uow):
                async with tenant_uow(execution_context.workspace_uuid) as uow:
                    result = await uow.execute(statement)
            else:
                result = await self.ap.persistence_mgr.execute_async(statement)
            if result.rowcount != 1:
                raise PluginConfigConflict('Plugin configuration changed concurrently')
            self._invalidate_workspace_caches(execution_context.workspace_uuid)
            if getattr(setting, 'tombstoned_at', None):
                return receipt
            binding = InstallationBinding(
                instance_uuid=execution_context.instance_uuid,
                workspace_uuid=execution_context.workspace_uuid,
                placement_generation=execution_context.placement_generation,
                installation_uuid=setting.installation_uuid,
                runtime_revision=next_revision,
                artifact_digest=setting.artifact_digest,
            )
            runtime_handler.register_installation_binding(
                binding,
                plugin_author=plugin_author,
                plugin_name=plugin_name,
            )
            desired = PluginInstallationDesiredState(
                binding=binding,
                enabled=setting.enabled,
                execution_mode=self._execution_mode_from_setting(setting),
            )
            is_legacy_oss = self.runtime_profile == 'oss_dev' and (
                not isinstance(setting.install_info, dict)
                or setting.install_info.get('_artifact_storage') != _PLUGIN_ARTIFACT_STORAGE_MARKER
            )
            if is_legacy_oss:
                bridge = self._legacy_oss_bridge_binding(execution_context)
                with runtime_handler.installation_scope(bridge):
                    await runtime_handler.set_plugin_config(plugin_author, plugin_name, config)
            else:
                await self._apply_desired_state(desired)
            self._known_desired_states[binding.installation_uuid] = desired
            self._invalidate_workspace_caches(execution_context.workspace_uuid)
        return receipt

    async def get_plugin_icon(self, plugin_author: str, plugin_name: str) -> dict[str, Any]:
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.get_plugin_icon(plugin_author, plugin_name)

    async def get_plugin_readme(self, plugin_author: str, plugin_name: str, language: str = 'en') -> str:
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.get_plugin_readme(plugin_author, plugin_name, language)

    async def get_plugin_logs(
        self,
        plugin_author: str,
        plugin_name: str,
        limit: int = 200,
        level: str | None = None,
    ) -> list[dict[str, Any]]:
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.get_plugin_logs(plugin_author, plugin_name, limit, level)

    async def get_plugin_logs_snapshot(
        self,
        plugin_author: str,
        plugin_name: str,
        limit: int = 200,
        level: str | None = None,
    ) -> dict[str, Any]:
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.get_plugin_logs_snapshot(plugin_author, plugin_name, limit, level)

    async def get_plugin_assets(self, plugin_author: str, plugin_name: str, filepath: str) -> dict[str, Any]:
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.get_plugin_assets(plugin_author, plugin_name, filepath)

    async def handle_page_api(
        self,
        plugin_author: str,
        plugin_name: str,
        page_id: str,
        endpoint: str,
        method: str,
        body: Any = None,
    ) -> dict[str, Any]:
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.handle_page_api(plugin_author, plugin_name, page_id, endpoint, method, body)

    def resolve_public_webhook(self, installation_uuid: str) -> tuple[str, bool] | None:
        """Normalize a public installation key without touching the database.

        Returns the key and whether this process already knows it. Only the
        one-Workspace OSS profile may go on to look up an unknown key.
        """
        try:
            normalized = str(uuid.UUID(installation_uuid))
        except (ValueError, AttributeError, TypeError):
            return None
        known = normalized in self._known_desired_states
        if not known and self.runtime_profile != 'oss_dev':
            return None
        return normalized, known

    async def handle_public_webhook(
        self,
        installation_uuid: str,
        webhook_name: str,
        request: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Route one public plugin webhook request to its installation.

        Like Bot webhooks, the opaque installation UUID in the URL is the only
        routing key: the Workspace comes from Core's own desired-state
        projection, never from request headers. Returns ``None`` when the URL
        does not resolve to an installation in this Core process.
        """
        resolved = self.resolve_public_webhook(installation_uuid)
        if resolved is None:
            return None
        normalized, _ = resolved
        if not self.is_enable_plugin or not self._runtime_available():
            return {'error': 'plugin_runtime_unavailable'}

        desired = self._known_desired_states.get(normalized)
        if desired is not None:
            execution_context = self._execution_from_binding(desired.binding)
        else:
            execution_context = self._execution_from_binding(
                await self.ap.workspace_service.get_local_execution_binding()
            )

        with bounded_executor.blocking_work_scope(execution_context.workspace_uuid):
            async with self._public_tenant_scope(execution_context.workspace_uuid):
                return await self._dispatch_public_webhook(execution_context, normalized, webhook_name, request)

    def _public_tenant_scope(self, workspace_uuid: str) -> contextlib.AbstractAsyncContextManager:
        persistence_mgr = getattr(self.ap, 'persistence_mgr', None)
        if getattr(getattr(persistence_mgr, 'mode', None), 'value', None) != 'cloud_runtime':
            return contextlib.nullcontext()
        return persistence_mgr.tenant_scope(workspace_uuid)

    async def _dispatch_public_webhook(
        self,
        execution_context: ExecutionContext,
        installation_uuid: str,
        webhook_name: str,
        request: dict[str, Any],
    ) -> dict[str, Any] | None:
        try:
            execution_context, settings = await self._prepare_workspace_context(execution_context)
        except WorkspaceError:
            return None
        except PluginRuntimeNotConnectedError:
            return {'error': 'plugin_runtime_unavailable'}
        if settings is None:
            settings = await self._load_workspace_settings(execution_context)
        setting = next((item for item in settings if item.installation_uuid == installation_uuid), None)
        if setting is None:
            return None
        delivery_id = f'webhook:{uuid.uuid4()}'
        started = time.monotonic()
        result: dict[str, Any] | None = None
        error: BaseException | None = None
        try:
            if not setting.enabled:
                result = {'error': 'plugin_disabled'}
                return result
            binding = await self._target_binding(setting.plugin_author, setting.plugin_name)
            runtime_handler = self._runtime_handler()
            with (
                runtime_handler.installation_scope(binding),
                self.webhook_deliveries.track(installation_uuid, delivery_id),
            ):
                result = await runtime_handler.handle_webhook_request(
                    setting.plugin_author,
                    setting.plugin_name,
                    webhook_name,
                    request,
                )
            return result
        except BaseException as exc:
            error = exc
            raise
        finally:
            await self._record_webhook_delivery(
                execution_context,
                setting,
                delivery_id=delivery_id,
                webhook_name=webhook_name,
                request=request,
                result=result,
                error=error,
                duration_ms=int((time.monotonic() - started) * 1000),
            )

    async def _record_webhook_delivery(
        self,
        execution_context: ExecutionContext,
        setting: Any,
        *,
        delivery_id: str,
        webhook_name: str,
        request: dict[str, Any],
        result: dict[str, Any] | None,
        error: BaseException | None,
        duration_ms: int,
    ) -> None:
        """Log one delivery and keep it in the Workspace event log.

        Observability never changes the webhook response: failures are logged.
        """
        from langbot_plugin.entities.io.errors import ActionCallTimeoutError

        plugin = f'{setting.plugin_author}/{setting.plugin_name}'
        response = (result or {}).get('response') or {}
        error_code = None
        detail = f'{type(error).__name__}: {error}'[:500] if error is not None else ''
        if isinstance(error, asyncio.CancelledError):
            # The caller went away (or Core is stopping) before the plugin answered.
            error_code, detail = 'webhook_cancelled', 'request cancelled before the plugin answered'
        elif error is not None:
            error_code = (
                'webhook_timeout'
                if isinstance(error, (ActionCallTimeoutError, TimeoutError, asyncio.TimeoutError))
                else 'webhook_handler_failed'
            )
        elif result is None:
            error_code = 'webhook_not_found'
        elif result.get('error'):
            error_code = str(result['error'])
            detail = str(result.get('error_detail') or '')[:500]
        if error_code:
            response_status = webhook_error_status(error_code)
        else:
            try:
                response_status = int(response.get('status', 200))
            except (TypeError, ValueError):
                response_status = webhook_error_status('webhook_handler_failed')
        try:
            body = base64.b64decode(request.get('body_base64') or '')
        except (ValueError, TypeError):
            body = b''
        try:
            response_bytes = len(base64.b64decode(response.get('body_base64') or ''))
        except (ValueError, TypeError):
            response_bytes = 0
        status = 'completed' if not error_code and response_status < 400 else 'failed'
        if status == 'failed' and not error_code:
            # The plugin itself answered with an error status.
            detail = f'plugin responded HTTP {response_status}'
        method = str(request.get('method') or '')
        path = str(request.get('path') or '')
        log = self.ap.logger.info if status == 'completed' else self.ap.logger.warning
        log(
            f'Plugin webhook delivery={delivery_id} plugin={plugin} webhook={webhook_name} '
            f'method={method} path={path or "/"} status={response_status} '
            f'{f"error={error_code} " if error_code else ""}duration_ms={duration_ms} bytes={len(body)}'
            f'{f" detail={detail!r}" if detail else ""}'
        )
        monitoring = getattr(self.ap, 'monitoring_service', None)
        if monitoring is None:
            return
        headers = request.get('headers') or {}
        handled_by = f'plugin:{plugin}'
        metadata = {
            'status': status,
            'handled_by': handled_by,
            'plugin': plugin,
            'installation_uuid': setting.installation_uuid,
            'webhook_name': webhook_name,
            'method': method,
            'path': path,
            'response_status': response_status,
            'error_code': error_code,
            'reason': ': '.join(filter(None, (error_code, detail))) or None,
            'duration_ms': duration_ms,
            'request_bytes': len(body),
            'response_bytes': response_bytes,
            'content_type': headers.get('content-type'),
            'user_agent': headers.get('user-agent'),
            'remote_addr': request.get('remote_addr'),
            'routes': [
                {
                    'status': 'delivered' if status == 'completed' else 'failed',
                    'target_type': 'plugin',
                    'target_uuid': handled_by,
                    'failure_code': error_code,
                    'reason': ': '.join(filter(None, (error_code, detail))) or None,
                    'route_ref': f'webhook:{webhook_name}',
                }
            ],
        }
        try:
            await monitoring.record_plugin_webhook_delivery(
                execution_context,
                event_id=delivery_id,
                summary=f'{method} {webhook_name}{path}',
                preview=webhook_request_preview(request, body),
                metadata=metadata,
            )
        except Exception as exc:
            self.ap.logger.warning(f'Failed to record plugin webhook delivery {delivery_id}: {exc}')

    async def list_plugin_webhooks(self, plugin_author: str, plugin_name: str) -> list[dict[str, Any]]:
        """Describe the public webhook URLs of one installed plugin."""
        _, setting = await self._setting_for_plugin(plugin_author, plugin_name)
        info = await self.get_plugin_info(plugin_author, plugin_name)
        components = (info or {}).get('components') or []
        api_config = self.ap.instance_config.data.get('api', {})
        webhook_prefix = str(api_config.get('webhook_prefix', 'http://127.0.0.1:5300') or '').rstrip('/')
        extra_webhook_prefix = str(api_config.get('extra_webhook_prefix', '') or '').rstrip('/')
        webhooks: list[dict[str, Any]] = []
        for component in components:
            manifest = ((component or {}).get('manifest') or {}).get('manifest') or {}
            if manifest.get('kind') != 'Webhook':
                continue
            metadata = manifest.get('metadata') or {}
            name = str(metadata.get('name') or '')
            if WEBHOOK_NAME_PATTERN.fullmatch(name) is None:
                continue
            path = f'/plugins/webhooks/{setting.installation_uuid}/{name}'
            webhooks.append(
                {
                    'name': name,
                    'label': metadata.get('label') or {},
                    'description': metadata.get('description') or {},
                    'webhook_url': path,
                    'webhook_full_url': f'{webhook_prefix}{path}',
                    'extra_webhook_full_url': f'{extra_webhook_prefix}{path}' if extra_webhook_prefix else '',
                }
            )
        return webhooks

    async def get_debug_info(self, execution_context: ExecutionContext) -> dict[str, Any]:
        """Get debug information including debug key and WS URL"""
        if not self.is_enable_plugin or not self._runtime_available():
            return {}
        return await self._runtime_handler().get_debug_info(execution_context)

    async def get_plugin_package(
        self,
        author: str,
        plugin_name: str,
        *,
        manifest_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a ``.lbpkg`` from a debug plugin's live source tree.

        Only debug plugins can be packaged: an installed plugin's on-disk
        directory is an extracted artifact, not the developer's source tree.
        """
        runtime_handler = self._runtime_handler()
        binding = await self._plugin_operation_binding(author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.get_plugin_package(
                author,
                plugin_name,
                manifest_overrides=manifest_overrides,
            )

    async def get_installed_plugin_package(self, author: str, plugin_name: str) -> dict[str, Any]:
        """Return the exact archive an installed local/GitHub plugin runs (LANG-439).

        Every installation persists its verified ``.lbpkg`` by digest, so the
        shared package is byte-identical to what this Workspace installed.
        Marketplace installations are refused: they already live on Space.
        """
        execution_context, setting = await self._setting_for_plugin(author, plugin_name)
        if setting.install_source not in (PluginInstallSource.LOCAL.value, PluginInstallSource.GITHUB.value):
            raise ValueError('Only locally installed or GitHub-installed plugins can be shared to LangBot Space')
        package = await self._load_artifact_package(execution_context, setting.artifact_digest)
        if package is None:
            raise ValueError('The installed plugin package is missing; reinstall the plugin and try again')
        manifest, _, _ = await asyncio.to_thread(
            inspect_plugin_archive_metadata,
            package,
            require_manifest=True,
        )
        metadata = (manifest or {}).get('metadata') or {}
        version = str(metadata.get('version') or '')
        return {
            'package': package,
            'filename': f'{author}-{plugin_name}-{version or "local"}.lbpkg',
            'install_source': setting.install_source,
            'version': version,
            'artifact_digest': setting.artifact_digest,
        }

    async def git_sync_plugin(
        self,
        author: str,
        plugin_name: str,
        *,
        repo_url: str = '',
        token: str = '',
        branch: str = '',
        commit_message: str = '',
        manifest_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Commit and push a debug plugin's working directory to GitHub."""
        runtime_handler = self._runtime_handler()
        binding = await self._plugin_operation_binding(author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.git_sync_plugin(
                author,
                plugin_name,
                repo_url=repo_url,
                token=token,
                branch=branch,
                commit_message=commit_message,
                manifest_overrides=manifest_overrides,
            )

    async def emit_event(
        self,
        event: events.BaseEventModel,
        bound_plugins: list[str] | None = None,
    ) -> context.EventContext:
        query = getattr(event, 'query', None)
        settings = None
        if query is not None:
            from ..pipeline.pool import get_query_execution_context

            _execution_context, settings = await self._prepare_workspace_context(
                get_query_execution_context(query), synchronize=bound_plugins != []
            )
        event_ctx = context.EventContext.from_event(event)

        if (bound_plugins == [] and query is not None) or not self.is_enable_plugin or not self._runtime_available():
            event_ctx._emitted_plugins = []
            event_ctx._response_sources = []
            return event_ctx

        runtime_handler = self._runtime_handler()
        emitted_plugins: list[Any] = []
        response_sources: list[dict[str, Any]] = []
        # Reuse the settings read under the reconciliation lock for this dispatch.
        bindings = await self._operation_bindings(include_plugins=bound_plugins, settings=settings)
        batch = (
            bindings if len(bindings) > 1 and getattr(runtime_handler, 'supports_event_batch', False) is True else None
        )
        batch_args = {'installation_bindings': batch} if batch is not None else {}
        media = (
            DashboardMedia(self.ap, _execution_context)
            if query is not None and hasattr(event, 'message_chain')
            else None
        )
        for binding in bindings:
            event_payload = event_ctx.model_dump(serialize_as_any=False)
            views = media.event_views(event_ctx.event, event_payload['event']) if media else ()
            deferred = {id(node): upload for entries in views for _, _, node, upload in entries}
            cleared = _shed_oversized_inline_media(event_payload, _EVENT_INLINE_MEDIA_BUDGET_BYTES, deferred=deferred)
            if media:
                originals = await media.materialize(views, deferred)
            if cleared:
                self.ap.logger.warning(
                    f'Event {event_ctx.event_name} carried more inline media than one Runtime message allows; '
                    f'cleared {sum(map(len, cleared.values()))} inline payload(s) before dispatch to plugins'
                )
            if query is not None:
                # Opt in to ``origin_query_uuid`` on plugin actions issued while
                # handling this event (monitoring attribution only). Older
                # Runtimes drop the unknown flag and relay nothing.
                event_payload['origin_attribution'] = True
            with runtime_handler.installation_scope(binding):
                result = await runtime_handler.emit_event(
                    event_payload,
                    include_plugins=bound_plugins,
                    **batch_args,
                )
            if cleared:
                _restore_inline_media(result['event_context'], cleared)
            event_ctx = context.EventContext.model_validate(result['event_context'])
            if media is not None:
                media.restore(event_ctx.event, result['event_context']['event'], originals)
            emitted_plugins.extend(result.get('emitted_plugins', []))
            response_sources.extend(result.get('response_sources', []))
            if batch is not None or event_ctx.is_prevented_postorder():
                break
        if query is not None:
            event_ctx.event.query = query
        event_ctx._emitted_plugins = emitted_plugins
        event_ctx._response_sources = response_sources

        return event_ctx

    async def notify_plugin_diagnostic(self, diagnostic: dict[str, Any]) -> None:
        """Best-effort diagnostic forwarding to the plugin runtime."""
        if not self.is_enable_plugin or not self._runtime_available():
            return
        try:
            runtime_handler = self._runtime_handler()
            plugin_ref = diagnostic.get('plugin') if isinstance(diagnostic, dict) else None
            if isinstance(plugin_ref, dict):
                author = plugin_ref.get('author') or plugin_ref.get('plugin_author')
                name = plugin_ref.get('name') or plugin_ref.get('plugin_name')
                if author and name:
                    binding = await self._target_binding(str(author), str(name))
                    with runtime_handler.installation_scope(binding):
                        await runtime_handler.notify_plugin_diagnostic(diagnostic)
                    return
            for binding in await self._operation_bindings():
                with runtime_handler.installation_scope(binding):
                    await runtime_handler.notify_plugin_diagnostic(diagnostic)
        except Exception as e:
            self.ap.logger.debug(f'Plugin diagnostic forwarding skipped: {e}')

    async def list_tools(self, bound_plugins: list[str] | None = None) -> list[ComponentManifest]:
        if not self.is_enable_plugin or not self._runtime_available():
            return []

        runtime_handler = self._runtime_handler()
        tools: list[ComponentManifest] = []
        seen: set[tuple[str, str]] = set()
        for binding in await self._operation_bindings(include_plugins=bound_plugins):
            with runtime_handler.installation_scope(binding):
                scoped = await runtime_handler.list_tools(include_plugins=bound_plugins)
            for raw_tool in scoped:
                tool = ComponentManifest.model_validate(raw_tool)
                key = (str(tool.owner), tool.metadata.name)
                if key not in seen:
                    seen.add(key)
                    tools.append(tool)
        return tools

    async def call_tool(
        self,
        tool_name: str,
        parameters: dict[str, Any],
        session: provider_session.Session,
        query_id: int,
        bound_plugins: list[str] | None = None,
        query_uuid: str | None = None,
    ) -> dict[str, Any]:
        if not self.is_enable_plugin:
            return {'error': 'Tool not found: plugin system is disabled'}
        await self.require_workspace_context(
            ExecutionContext(
                instance_uuid=session.instance_uuid,
                workspace_uuid=session.workspace_uuid,
                placement_generation=session.placement_generation,
                query_uuid=query_uuid,
                bot_uuid=session.bot_uuid,
            )
        )
        binding = await self._target_binding_for_component(
            tool_name,
            component_kind='tool',
            include_plugins=bound_plugins,
        )
        runtime_handler = self._runtime_handler()
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.call_tool(
                tool_name,
                parameters,
                session.model_dump(serialize_as_any=True),
                query_id,
                query_uuid=query_uuid,
                include_plugins=bound_plugins,
            )

    async def list_plugin_registrations(self, include_plugins):
        if not self.is_enable_plugin or not self._runtime_available():
            return {}
        handler = self._runtime_handler()
        registrations = {}
        for binding in await self._operation_bindings(include_plugins=include_plugins):
            with handler.installation_scope(binding):
                scoped = await handler.list_plugin_registrations(include_plugins)
            if scoped is None:
                return None
            registrations.update(scoped)
        return registrations

    async def list_commands(self, bound_plugins: list[str] | None = None) -> list[ComponentManifest]:
        if not self.is_enable_plugin or not self._runtime_available():
            return []

        runtime_handler = self._runtime_handler()
        commands: list[ComponentManifest] = []
        seen: set[tuple[str, str]] = set()
        for binding in await self._operation_bindings(include_plugins=bound_plugins):
            with runtime_handler.installation_scope(binding):
                scoped = await runtime_handler.list_commands(include_plugins=bound_plugins)
            for raw_command in scoped:
                command = ComponentManifest.model_validate(raw_command)
                key = (str(command.owner), command.metadata.name)
                if key not in seen:
                    seen.add(key)
                    commands.append(command)
        return commands

    async def execute_command(
        self, command_ctx: command_context.ExecuteContext, bound_plugins: list[str] | None = None
    ) -> typing.AsyncGenerator[command_context.CommandReturn, None]:
        if not self.is_enable_plugin or not self._runtime_available():
            yield command_context.CommandReturn(error=command_errors.CommandNotFoundError(command_ctx.command))
            return

        await self.require_workspace_context(
            ExecutionContext(
                instance_uuid=command_ctx.instance_uuid,
                workspace_uuid=command_ctx.workspace_uuid,
                placement_generation=command_ctx.placement_generation,
                query_uuid=command_ctx.query_uuid,
            )
        )
        binding = await self._target_binding_for_component(
            command_ctx.command,
            component_kind='command',
            include_plugins=bound_plugins,
        )
        runtime_handler = self._runtime_handler()
        gen = runtime_handler.execute_command(
            command_ctx.model_dump(serialize_as_any=True),
            include_plugins=bound_plugins,
        )
        async with contextlib.aclosing(self._installation_scoped_stream(runtime_handler, binding, gen)) as scoped:
            async for ret in scoped:
                yield command_context.CommandReturn.model_validate(ret)

    # Runner methods
    async def wait_for_runner_plugin(self, plugin_author: str, plugin_name: str) -> None:
        """Wait for an enabled installation, without granting or enabling it."""
        if not self.is_enable_plugin:
            raise ValueError('The plugin system is disabled. Enable it in the instance configuration.')
        try:
            _, setting = await self._setting_for_plugin(plugin_author, plugin_name)
        except ValueError as exc:
            if str(exc) != f'Plugin {plugin_author}/{plugin_name} is not installed in this Workspace':
                raise
            raise ValueError(
                'The Runner plugin is not installed in this Workspace. Open Plugins to install it; '
                'if installation failed, check the installation task and runtime logs, then retry.'
            ) from None
        if getattr(setting, 'tombstoned_at', None):
            raise PluginTombstonedError(
                'The Runner plugin was unloaded due to inactivity. Open Plugins in the workspace to reinstall it.'
            )
        if not setting.enabled:
            from ..api.application.plugin_permissions import permission_status

            if permission_status(self.ap, setting)['pending_confirmation']:
                raise ValueError('The Runner plugin requires permission confirmation. Open Plugins to review it.')
            raise ValueError('The Runner plugin is disabled. Open Plugins to enable it.')
        try:
            async with asyncio.timeout(30):
                await self._wait_for_installed_plugin_ready(plugin_author, plugin_name, None)
        except TimeoutError as exc:
            raise RuntimeError(self._build_plugin_startup_failure_message(plugin_author, plugin_name, None)) from exc

    async def list_runners(self, bound_plugins: list[str] | None = None) -> list[dict[str, Any]]:
        """List all available Runner components.

        Returns list of dicts with plugin_author, plugin_name, runner_name, manifest, etc.
        """
        if not self.is_enable_plugin:
            return []

        if not self._runtime_available():
            return []
        runtime_handler = self._runtime_handler()
        runners: list[dict[str, Any]] = []
        for binding in await self._operation_bindings(include_plugins=bound_plugins):
            with runtime_handler.installation_scope(binding):
                runners.extend(await runtime_handler.list_runners(include_plugins=bound_plugins))
        return runners

    async def run_runner(
        self,
        plugin_author: str,
        plugin_name: str,
        runner_name: str,
        context: dict[str, Any],
    ) -> typing.AsyncGenerator[dict[str, Any], None]:
        """Run an Runner from a plugin.

        Args:
            plugin_author: Plugin author
            plugin_name: Plugin name
            runner_name: Runner component name
            context: RunnerContext as dict

        Yields:
            RunnerResult dicts
        """
        if not self.is_enable_plugin:
            # Return a protocol-level failure result.
            yield {
                'type': 'run.failed',
                'data': {
                    'error': 'Plugin system is disabled',
                    'code': 'plugin.disabled',
                    'retryable': False,
                },
            }
            return

        workspace_id = (context.get('conversation') or {}).get('workspace_id') or (context.get('runtime') or {}).get(
            'metadata', {}
        ).get('workspace_id')
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ValueError('Runner execution requires a Workspace')
        execution_context = await self._current_execution_context()
        if workspace_id.strip() != execution_context.workspace_uuid:
            raise WorkspaceNotFoundError('Plugin resource not found')
        await self.require_workspace_context(execution_context)
        binding = await self._target_binding(
            plugin_author,
            plugin_name,
            require_enabled=True,
        )
        runtime_handler = self._runtime_handler()
        gen = runtime_handler.run_runner(plugin_author, plugin_name, runner_name, context)
        async with contextlib.aclosing(self._installation_scoped_stream(runtime_handler, binding, gen)) as scoped:
            async for ret in scoped:
                yield ret

    @staticmethod
    async def _installation_scoped_stream(runtime_handler, binding, gen):
        """Keep ContextVar tokens inside a single resume, never across yields.

        Consumers may use a different Task for each anext (e.g. wait_for).
        Reset the installation before exposing a result to the consumer, and
        re-enter the same immutable binding for transport cleanup.
        """
        try:
            while True:
                with runtime_handler.installation_scope(binding):
                    try:
                        result = await anext(gen)
                    except StopAsyncIteration:
                        return
                yield result
        finally:
            with runtime_handler.installation_scope(binding):
                await gen.aclose()

    async def retrieve_knowledge(
        self,
        plugin_author: str,
        plugin_name: str,
        retriever_name: str,
        retrieval_context: dict[str, Any],
    ) -> dict[str, Any]:
        """Retrieve knowledge using a KnowledgeEngine instance."""
        if not self.is_enable_plugin or not self._runtime_available():
            return {'results': []}

        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.retrieve_knowledge(
                plugin_author,
                plugin_name,
                retriever_name,
                retrieval_context,
            )

    def dispose(self):
        """Best-effort synchronous compatibility wrapper; prefer ``aclose``."""
        self._closing = True
        if self.heartbeat_task is not None:
            self.heartbeat_task.cancel()
            self.heartbeat_task = None
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        for task in (
            getattr(self, 'handler_task', None),
            self._transport_task,
        ):
            if task is not None:
                task.cancel()
        ctrl = getattr(self, 'ctrl', None)
        process = getattr(ctrl, 'process', None)
        if process is not None and process.returncode is None:
            process.terminate()

    @staticmethod
    def _parse_plugin_id(plugin_id: str) -> tuple[str, str]:
        """Parse a plugin ID string into (author, name).

        Args:
            plugin_id: Plugin ID in 'author/name' format.

        Returns:
            Tuple of (plugin_author, plugin_name).

        Raises:
            ValueError: If plugin_id is not in the expected 'author/name' format.
        """
        segments = plugin_id.split('/')
        if len(segments) != 2 or not all(segments):
            raise ValueError(
                f"Invalid plugin_id format: '{plugin_id}'. Expected 'author/name' format (e.g. 'langbot/rag-engine')."
            )
        return segments[0], segments[1]

    async def call_rag_ingest(self, plugin_id: str, context_data: dict[str, Any]) -> dict[str, Any]:
        """Call plugin to ingest document.

        Args:
            plugin_id: Target plugin ID (author/name).
            context_data: IngestionContext data.
        """
        plugin_author, plugin_name = self._parse_plugin_id(plugin_id)
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.rag_ingest_document(plugin_author, plugin_name, context_data)

    async def call_rag_delete_document(self, plugin_id: str, document_id: str, kb_id: str) -> bool:
        plugin_author, plugin_name = self._parse_plugin_id(plugin_id)
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.rag_delete_document(plugin_author, plugin_name, document_id, kb_id)

    async def get_rag_creation_schema(self, plugin_id: str) -> dict[str, Any]:
        plugin_author, plugin_name = self._parse_plugin_id(plugin_id)
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.get_rag_creation_schema(plugin_author, plugin_name)

    async def get_rag_retrieval_schema(self, plugin_id: str) -> dict[str, Any]:
        plugin_author, plugin_name = self._parse_plugin_id(plugin_id)
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.get_rag_retrieval_schema(plugin_author, plugin_name)

    async def rag_on_kb_create(self, plugin_id: str, kb_id: str, config: dict[str, Any]) -> dict[str, Any]:
        """Notify plugin about KB creation."""
        plugin_author, plugin_name = self._parse_plugin_id(plugin_id)
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.rag_on_kb_create(plugin_author, plugin_name, kb_id, config)

    async def rag_on_kb_delete(self, plugin_id: str, kb_id: str) -> dict[str, Any]:
        """Notify plugin about KB deletion."""
        plugin_author, plugin_name = self._parse_plugin_id(plugin_id)
        runtime_handler = self._runtime_handler()
        binding = await self._target_binding(plugin_author, plugin_name)
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.rag_on_kb_delete(plugin_author, plugin_name, kb_id)

    async def call_rag_retrieve(
        self, plugin_id: str, retrieval_context: dict[str, Any], *, context: ExecutionContext
    ) -> dict[str, Any]:
        """Call plugin to retrieve knowledge.

        Args:
            plugin_id: Target plugin ID (author/name).
            retrieval_context: RetrievalContext data.
            context: Trusted Workspace execution context for this retrieval.
        """
        plugin_author, plugin_name = self._parse_plugin_id(plugin_id)
        binding = await self._target_binding(plugin_author, plugin_name, context=context)
        runtime_handler = self._runtime_handler()
        with runtime_handler.installation_scope(binding):
            return await runtime_handler.retrieve_knowledge(plugin_author, plugin_name, '', retrieval_context)

    async def list_knowledge_engines(self) -> list[dict[str, Any]]:
        """List all available Knowledge Engines from plugins.

        Returns a list of Knowledge Engines with their capabilities and configuration schemas.
        """
        if not self.is_enable_plugin or not self._runtime_available():
            return []

        runtime_handler = self._runtime_handler()
        engines: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for binding in await self._operation_bindings():
            with runtime_handler.installation_scope(binding):
                scoped = await runtime_handler.list_knowledge_engines()
            for engine in scoped:
                key = (str(engine.get('plugin_id', '')), str(engine.get('name', '')))
                if key not in seen:
                    seen.add(key)
                    engines.append(engine)
        return engines
