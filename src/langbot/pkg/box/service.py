from __future__ import annotations

import asyncio
import base64
import contextlib
import collections
import datetime as _dt
import enum
import functools
import hashlib
import ipaddress
import json
import mimetypes
import os
import posixpath
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

import pydantic

from langbot_plugin.box.client import BoxRuntimeClient
from langbot_plugin.entities.io.context import ActionContext
from .admission import SandboxAdmissionController
from .backend_policy import PLATFORM_BACKENDS, BackendPolicy
from .billing import SandboxBilling
from ..cloud.box_policy import cloud_box_policy
from .config import get_box_config, get_raw_box_config
from .connector import BoxRuntimeConnector
from .export_errors import export_error, script_export_error, transport_export_error
from ..telemetry import features as telemetry_features
from ..utils import perf
from ..api.http.context import ExecutionContext
from ..api.http.service.tenant import TenantContext, require_workspace_uuid
from ..entity.shared_sandbox import SharedSandbox
from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxError,
    BoxQueueFullError,
    BoxQueueTimeoutError,
    BoxRuntimeUnavailableError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxValidationError,
)
from langbot_plugin.box.models import (
    BUILTIN_PROFILES,
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxHostMountMode,
    BoxManagedProcessInfo,
    BoxManagedProcessSpec,
    BoxProfile,
    BoxSpec,
    SandboxAdmissionGrant,
)

_INT_ADAPTER = pydantic.TypeAdapter(int)
_UTC = _dt.timezone.utc
_MAX_RECENT_ERRORS = 50
_MIB = 1024 * 1024
_WORKSPACE_LIMIT_KEYS = (
    'timeout_sec',
    'idle_ttl_sec',
    'max_sessions',
    'cpus',
    'memory_mb',
    'pids_limit',
    'workspace_quota_mb',
)


def _validate_filename_component(value: str) -> str:
    normalized = str(value or '').strip()
    if (
        not normalized
        or normalized in {'.', '..'}
        or '/' in normalized
        or '\\' in normalized
        or '\x00' in normalized
        or len(os.fsencode(normalized)) > 240
    ):
        raise BoxValidationError('Unsafe Workspace path component')
    return normalized


if TYPE_CHECKING:
    from langbot_plugin.box.models import E2BConnectionConfig

    from ..cloud.sandbox_config import CloudSandboxConfigSnapshot
    from ..core import app as core_app
    import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query


@dataclass(frozen=True, slots=True)
class WorkspaceSandboxSelection(Mapping):
    backend: str | None
    credential_source: Literal['workspace', 'deployment', 'platform', 'none']
    settings_revision: str | None
    e2b_config: Mapping | None = field(repr=False)
    limits: Mapping
    platform_config: CloudSandboxConfigSnapshot | None = field(default=None, repr=False)

    def __getitem__(self, key):
        # Runner and MCP contexts carry the historical serializable selection fields.
        if key == 'backend':
            return self.backend
        if key == 'e2b':
            if self.e2b_config is None:
                return {}
            return {'revision': self.settings_revision, 'config': dict(self.e2b_config)}
        if key == 'limits':
            return {**self.limits, 'config': dict(self.limits['config'])} if self.limits else {}
        raise KeyError(key)

    def __iter__(self):
        return iter(('backend', 'e2b', 'limits'))

    def __len__(self):
        return 3


class BoxService:
    def __init__(
        self,
        ap: core_app.Application,
        client: BoxRuntimeClient | None = None,
        output_limit_chars: int = 4000,
    ):
        self.ap = ap
        self._cloud_managed = bool(getattr(getattr(ap, 'deployment', None), 'multi_workspace_enabled', False))
        self._enabled = self._load_enabled()
        self._runtime_connector: BoxRuntimeConnector | None = None
        if client is None:
            # Always construct a connector — its __init__ is side-effect free
            # (no I/O, no subprocess). When ``box.enabled = false`` we simply
            # skip ``connector.initialize()`` so no connection is attempted.
            self._runtime_connector = BoxRuntimeConnector(ap, runtime_disconnect_callback=self._on_runtime_disconnect)
            client = self._runtime_connector.client
        self.client = client
        from langbot_plugin.box import errors as sdk_box_errors
        from langbot_plugin.skill_store import SkillStore

        if (
            not hasattr(sdk_box_errors, 'BoxArtifactNotPreparedError')
            or 'expected_session_generation' not in BoxSpec.model_fields
            or not callable(getattr(SkillStore, 'list_publication_manifest_resources', None))
            or any(
                not callable(getattr(client, name, None))
                for name in ('upload_file', 'download_file', 'prepare_artifact', 'cleanup_run_files')
            )
        ):
            raise BoxValidationError('Network Box execution requires an updated Core and Box SDK')
        self.output_limit_chars = output_limit_chars
        self.profile = self._load_profile()
        self._backend_policy = BackendPolicy.from_config(get_box_config(ap))
        self.custom_image = self._load_custom_image()
        self.workspace_quota_mb = self._load_workspace_quota_mb()
        self.default_env = self._load_default_env()
        self._admission_policy = cloud_box_policy(get_box_config(ap)) if self._cloud_managed else None
        self._admission = (
            SandboxAdmissionController(
                ap,
                self.client,
                policy=self._admission_policy,
            )
            if self._cloud_managed and self._admission_policy is not None
            else None
        )
        self._recent_errors: collections.deque[dict] = collections.deque(maxlen=_MAX_RECENT_ERRORS)
        self._shutdown_task = None
        self._reconnect_task: asyncio.Task | None = None
        self._connection_epoch: int = 0
        self._pending_disconnect: bool = False
        self._sync_max_sessions_lock = asyncio.Lock()
        self._closing = False
        self._available = False
        # Backend identity is stable for one connected Box Runtime. Avoid a
        # round-trip for every Runner Box acquisition and clear it on reconnect.
        self._runtime_backend_info: dict | None = None
        self._runtime_backend_info_lock = asyncio.Lock()
        self._managed_process_capabilities: dict[str, bool] = {}
        self._managed_process_capabilities_lock = asyncio.Lock()
        self._runtime_max_sessions: int | None = None
        self._connector_error: str = ''
        self._reconnecting = False
        self._usage_report_task: asyncio.Task | None = None
        self._billing = SandboxBilling(ap, client)
        # Aggregate usage-delivery counters for the Cloud runtime ops channel.
        self._usage_stats: dict[str, object] = {
            'flushes': 0,
            'acked_total': 0,
            'failures': 0,
            'last_acked_at': None,
            'last_error': None,
        }

    @functools.cached_property
    def assistant(self):
        """The sandbox of the workspace assistant."""
        from .assistant import AssistantSandbox

        return AssistantSandbox(self)

    @property
    def enabled(self) -> bool:
        """Whether Box is enabled in config. False means the operator has
        deliberately turned the sandbox off via ``box.enabled = false``.
        Disabled and "enabled but unavailable" are reported as the same
        ``available = False`` to consumers, but distinguished in get_status."""
        return self._enabled

    @property
    def managed_admission_required(self) -> bool:
        return self._cloud_managed

    async def initialize(self):
        self._runtime_backend_info = None
        self._managed_process_capabilities.clear()
        self._runtime_max_sessions = None
        if not self._enabled:
            # Disabled by config: do NOT connect to a remote runtime, do NOT
            # fork a stdio subprocess. Every consumer of box_service should
            # gate on ``available`` and degrade gracefully.
            self._available = False
            self._connector_error = 'Box runtime is disabled in config (box.enabled = false)'
            self.ap.logger.info(
                'Box runtime disabled by config; sandbox features (exec/read/write/edit, '
                'stdio MCP, executable package scripts) will be unavailable.'
            )
            return
        try:
            if self._runtime_connector is not None:
                await self._runtime_connector.initialize()
            else:
                await self.client.initialize()
            await self._verify_cloud_runtime()
            self._available = True
            self._connector_error = ''
            await self._sync_runtime_max_sessions(self.workspace_limit_defaults().get('max_sessions'))
            if getattr(self.ap, 'cloud_usage_reporter', None) is not None and self._usage_report_task is None:
                self._usage_report_task = asyncio.create_task(self._usage_report_loop())
            self.ap.logger.info(f'LangBot Box runtime initialized: profile={self.profile.name}')
        except Exception as exc:
            from langbot_plugin.box import errors as sdk_box_errors

            compatibility_error = getattr(sdk_box_errors, 'BoxRuntimeCompatibilityError', None)
            if compatibility_error is not None and (
                isinstance(exc, compatibility_error) or isinstance(exc.__cause__, compatibility_error)
            ):
                if self._cloud_managed:
                    await self._abort_failed_cloud_initialization()
                raise
            self.ap.logger.warning(f'LangBot Box runtime unavailable, sandbox features disabled: {exc}')
            self._available = False
            self._connector_error = str(exc)
            if self._cloud_managed:
                await self._abort_failed_cloud_initialization()
                raise

    async def _abort_failed_cloud_initialization(self) -> None:
        """Close a connected Cloud transport before propagating readiness failure.

        Connector initialization starts control and heartbeat tasks before Core
        performs the stricter Cloud readiness challenge. If that challenge
        fails, startup must remain fail-closed without leaving those tasks free
        to schedule reconnect work while the application loop is unwinding.
        """

        self._closing = True
        self._available = False
        reconnect_task = self._reconnect_task
        self._reconnect_task = None
        self._reconnecting = False
        if reconnect_task is not None and reconnect_task is not asyncio.current_task():
            reconnect_task.cancel()
            await asyncio.gather(reconnect_task, return_exceptions=True)

        connector = self._runtime_connector
        if connector is None:
            return
        connector.runtime_disconnect_callback = None
        try:
            await connector.aclose()
        except Exception:
            # Cleanup failure must not replace the readiness error which caused
            # Cloud startup to fail closed.
            self.ap.logger.exception('Failed to close Box runtime after Cloud readiness validation failed')

    async def _on_runtime_disconnect(self, connector: BoxRuntimeConnector) -> None:
        """Called by the connector when the Box runtime connection drops.

        Spawns a background reconnection loop so the caller is not blocked.
        Skipped entirely when Box is disabled by config — that path should
        never have connected in the first place.
        """
        if not self._enabled or self._closing:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if loop.is_closed():
            return
        self._connection_epoch += 1
        self._pending_disconnect = True
        self._available = False
        self._runtime_backend_info = None
        self._managed_process_capabilities.clear()
        self._runtime_max_sessions = None
        self._connector_error = 'Disconnected from Box runtime'
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnecting = True
        self.ap.logger.warning('Box runtime disconnected, sandbox features temporarily disabled.')
        reconnect = self._reconnect_loop(connector)
        try:
            self._reconnect_task = loop.create_task(reconnect)
        except RuntimeError:
            # The loop may begin closing between get_running_loop() and task
            # creation. Explicitly close the coroutine so shutdown emits no
            # "coroutine was never awaited" warning.
            reconnect.close()
            self._reconnecting = False
            self._reconnect_task = None

    async def _reconnect_loop(self, connector: BoxRuntimeConnector) -> None:
        """Retry reconnection with exponential backoff (3s → 60s max)."""
        delay = 3
        max_delay = 60
        try:
            while not self._closing:
                self.ap.logger.info(f'Attempting to reconnect to Box runtime in {delay}s...')
                if delay:
                    await asyncio.sleep(delay)
                self._pending_disconnect = False
                epoch = self._connection_epoch
                try:
                    await connector.reconnect()
                    if self._pending_disconnect:
                        delay = 0
                        continue
                    await self._verify_cloud_runtime()
                    if not self._pending_disconnect:
                        await self._sync_runtime_max_sessions(self.workspace_limit_defaults().get('max_sessions'))
                    if self._pending_disconnect or epoch != self._connection_epoch:
                        delay = 0
                        continue
                    self._available = True
                    self._connector_error = ''
                    self.ap.logger.info('Box runtime reconnected, sandbox features restored.')
                    return
                except Exception as exc:
                    self._connector_error = str(exc)
                    self.ap.logger.warning(f'Box runtime reconnection failed: {exc}')
                    delay = 0 if self._pending_disconnect else min(delay * 2 or 3, max_delay)
        finally:
            self._reconnecting = False
            self._reconnect_task = None

    async def _verify_cloud_runtime(self) -> None:
        if not self._cloud_managed:
            return
        assert self._admission_policy is not None
        expected_backend = self._admission_policy.required_backend
        backend_info = await self.client.get_backend_info()
        if (
            not isinstance(backend_info, dict)
            or backend_info.get('name') != expected_backend
            or backend_info.get('available') is not True
            or not isinstance(backend_info.get('readiness'), dict)
            or backend_info['readiness'].get('mode') != 'grant_enforced'
        ):
            raise BoxValidationError(f'Cloud Box {expected_backend} isolation readiness failed')
        self._billing.configure(backend_info)

    @property
    def available(self) -> bool:
        return self._available

    @staticmethod
    def _execution_context(context: TenantContext) -> ExecutionContext:
        workspace_uuid = require_workspace_uuid(context)
        instance_uuid = str(getattr(context, 'instance_uuid', '') or '').strip()
        generation = getattr(context, 'placement_generation', None)
        if not instance_uuid:
            raise BoxValidationError('Box operations require an explicit instance UUID')
        if isinstance(generation, bool) or not isinstance(generation, int) or generation <= 0:
            raise BoxValidationError('Box operations require a positive placement generation')
        return ExecutionContext(
            instance_uuid=instance_uuid,
            workspace_uuid=workspace_uuid,
            placement_generation=generation,
            bot_uuid=getattr(context, 'bot_uuid', None),
            pipeline_uuid=getattr(context, 'pipeline_uuid', None),
            query_uuid=getattr(context, 'query_uuid', None),
            entitlement_revision=getattr(context, 'entitlement_revision', 0),
        )

    @classmethod
    def _query_execution_context(cls, query: pipeline_query.Query) -> ExecutionContext:
        attached_context = getattr(query, '_execution_context', None)
        if isinstance(attached_context, ExecutionContext):
            return cls._execution_context(attached_context)
        return cls._execution_context(
            ExecutionContext(
                instance_uuid=str(getattr(query, 'instance_uuid', '') or ''),
                workspace_uuid=str(getattr(query, 'workspace_uuid', '') or ''),
                placement_generation=getattr(query, 'placement_generation', 0) or 0,
                bot_uuid=getattr(query, 'bot_uuid', None),
                pipeline_uuid=getattr(query, 'pipeline_uuid', None),
                query_uuid=getattr(query, 'query_uuid', None),
                entitlement_revision=getattr(query, 'entitlement_revision', 0),
            )
        )

    @classmethod
    def _action_context(cls, context: TenantContext) -> ActionContext:
        execution_context = cls._execution_context(context)
        return ActionContext(
            instance_uuid=execution_context.instance_uuid,
            workspace_uuid=execution_context.workspace_uuid,
            placement_generation=execution_context.placement_generation,
        )

    async def _validated_execution_context(self, context: TenantContext) -> ExecutionContext:
        """Resolve and fence a tenant context before touching shared Box state."""

        execution_context = self._execution_context(context)
        binding = await self.ap.workspace_service.get_execution_binding(
            execution_context.workspace_uuid,
            expected_generation=execution_context.placement_generation,
        )
        if binding.instance_uuid != execution_context.instance_uuid:
            raise BoxValidationError('Box execution context belongs to another LangBot instance')
        if (
            str(getattr(binding, 'workspace_uuid', '') or '') != execution_context.workspace_uuid
            or getattr(binding, 'placement_generation', None) != execution_context.placement_generation
        ):
            raise BoxValidationError('Box execution context belongs to a stale Workspace placement')
        return execution_context

    async def require_workspace_sandbox(self, context: TenantContext) -> ExecutionContext:
        """Fence a Workspace and install its short-lived Cloud admission grant.

        OSS keeps the existing singleton behavior and does not require a
        Control Plane entitlement. Cloud always resolves a fresh generic
        entitlement before a sandbox-visible operation.
        """

        execution_context = await self._validated_execution_context(context)
        await self._require_validated_workspace_sandbox(execution_context)
        return execution_context

    async def flush_cloud_sandbox_usage(self) -> int:
        return await self._billing.flush() if self._available else 0

    async def _usage_report_loop(self) -> None:
        while not self._closing:
            try:
                await asyncio.sleep(30)
                if self._closing:
                    break
                acked = await self.flush_cloud_sandbox_usage()
                self._usage_stats['flushes'] += 1
                self._usage_stats['last_error'] = None
                if acked:
                    self._usage_stats['acked_total'] += acked
                    self._usage_stats['last_acked_at'] = _dt.datetime.now(_UTC).isoformat()
            except asyncio.CancelledError:
                break
            except Exception as err:
                self._usage_stats['failures'] += 1
                self._usage_stats['last_error'] = type(err).__name__
                self.ap.logger.warning(f'Cloud sandbox usage report failed ({type(err).__name__})')

    async def _require_validated_workspace_sandbox(
        self,
        execution_context: ExecutionContext,
        selection: WorkspaceSandboxSelection | None = None,
        *,
        may_create: bool = False,
    ) -> SandboxAdmissionGrant | None:
        if not self._available or self._closing:
            raise BoxRuntimeUnavailableError(
                'Box runtime is not available. Configure an available Box backend before using Box features.'
            )
        if self._cloud_managed:
            if self._admission is None:
                raise BoxAdmissionError('Cloud Box sandbox admission is unavailable')
            if selection is None:
                selection = await self.resolve_workspace_selection(execution_context)
            if may_create and selection.credential_source == 'platform':
                await self._billing.require_balance(execution_context.workspace_uuid, selection.platform_config)
            return await self._admission.require(
                execution_context, backend=selection.backend, credential_source=selection.credential_source
            )

    async def custom_session_scope(self, context: TenantContext) -> bool:
        execution = await self._validated_execution_context(context)
        grant = await self._require_validated_workspace_sandbox(execution)
        return bool(grant and grant.custom_scope)

    async def assistant_session_name(self, context: TenantContext) -> str:
        return 'assistant' if await self.custom_session_scope(context) else 'global'

    @property
    def assistant_public_network(self) -> bool:
        policy = self._admission_policy
        return bool(
            self._cloud_managed
            and policy
            and policy.required_backend == 'opensandbox'
            and policy.assistant_public_network
        )

    async def is_workspace_sandbox_available(self, context: TenantContext) -> bool:
        """Return tenant-specific availability for UI and tool discovery.

        This method deliberately catches entitlement failures so callers can
        hide tools without leaking plan details. Direct execution APIs use
        :meth:`require_workspace_sandbox` and retain an explicit failure.
        """

        if not self._available:
            return False
        try:
            await self.require_workspace_sandbox(context)
            return True
        except Exception:
            return False

    async def prepare_skill_artifact(
        self,
        context: TenantContext,
        name: str,
        revision: str,
        *,
        skip_probe: bool = False,
    ) -> dict:
        """Prepare an already-authorized pinned publication in the Runtime cache.

        This Host-only seam does not grant a plugin or run access to a Skill.
        Callers must resolve their resource authorization before using it.
        """
        timing_started = time.perf_counter()
        execution_context = await self.require_workspace_sandbox(context)
        placement_ms = (time.perf_counter() - timing_started) * 1000
        prepare = getattr(self.client, 'prepare_artifact', None)
        if not callable(prepare):
            raise BoxValidationError('Runtime artifact caching requires a compatible SDK; update Core and SDK together')
        from langbot_plugin.box.models import ARTIFACT_MOUNT_ROOT, BoxArtifactDescriptor

        if not revision:
            raise BoxValidationError('Runtime artifacts require an explicit pinned revision')
        metadata_uow_ms = 0.0
        probe_rpc_ms = 0.0
        content_read_ms = 0.0
        transfer_rpc_ms = 0.0
        cache_hit = False
        archive_bytes = 0
        if skip_probe:
            content_started = time.perf_counter()
            package = await self.ap.skill_repository.get_skill_package(execution_context, name, revision)
            content_read_ms = (time.perf_counter() - content_started) * 1000
        else:
            metadata_started = time.perf_counter()
            package = await self.ap.skill_repository.get_skill_package(
                execution_context, name, revision, metadata_only=True
            )
            metadata_uow_ms = (time.perf_counter() - metadata_started) * 1000
        descriptor = BoxArtifactDescriptor(
            content_digest=package['revision'],
            manifest=package['manifest'],
            archive_size=package['size'],
            archive_sha256=package['sha256'],
        )
        if descriptor.content_digest != revision:
            raise BoxValidationError('Skill package does not match the pinned revision')
        initial_content = package.get('content')
        if initial_content is not None:
            archive_bytes = len(initial_content)
            transfer_started = time.perf_counter()
            receipt = await prepare(descriptor, initial_content, action_context=self._action_context(execution_context))
            transfer_rpc_ms = (time.perf_counter() - transfer_started) * 1000
        else:
            probe_started = time.perf_counter()
            receipt = await prepare(descriptor, None, action_context=self._action_context(execution_context))
            probe_rpc_ms = (time.perf_counter() - probe_started) * 1000
            if receipt.get('ready') is True:
                cache_hit = True
            else:
                content_started = time.perf_counter()
                content_package = await self.ap.skill_repository.get_skill_package(execution_context, name, revision)
                content_read_ms = (time.perf_counter() - content_started) * 1000
                if any(content_package[key] != package[key] for key in ('revision', 'manifest', 'size', 'sha256')):
                    raise BoxValidationError('Skill package metadata changed during artifact preparation')
                archive_bytes = len(content_package['content'])
                transfer_started = time.perf_counter()
                receipt = await prepare(
                    descriptor, content_package['content'], action_context=self._action_context(execution_context)
                )
                transfer_rpc_ms = (time.perf_counter() - transfer_started) * 1000
        post_started = time.perf_counter()
        await self._validated_execution_context(execution_context)
        post_placement_ms = (time.perf_counter() - post_started) * 1000
        expected_mount = f'{ARTIFACT_MOUNT_ROOT}/{revision[7:]}'
        if (
            receipt.get('ready') is not True
            or receipt.get('content_digest') != revision
            or receipt.get('mount_path') != expected_mount
        ):
            raise BoxValidationError('Runtime artifact receipt does not match the pinned publication')
        self.ap.logger.info(
            'box_artifact_prepare_timing '
            f'workspace_uuid={execution_context.workspace_uuid} skill={name} '
            f'skip_probe={skip_probe} cache_hit={cache_hit} '
            f'placement_ms={placement_ms:.3f} metadata_uow_ms={metadata_uow_ms:.3f} '
            f'probe_rpc_ms={probe_rpc_ms:.3f} content_read_ms={content_read_ms:.3f} '
            f'transfer_rpc_ms={transfer_rpc_ms:.3f} post_placement_ms={post_placement_ms:.3f} '
            f'archive_bytes={archive_bytes} '
            f'total_ms={(time.perf_counter() - timing_started) * 1000:.3f}'
        )
        return receipt

    async def prepare_execution_artifacts(
        self,
        query,
        context: TenantContext | None = None,
        *,
        on_cache_miss: bool = False,
    ) -> list[dict]:
        """Compose Runtime references only from the current run's authorized pins."""
        if query is None:
            return []
        from ..provider.tools.loaders.skill import get_activated_skills

        context = context or self._query_execution_context(query)
        unique_skills: dict[str, str] = {}
        for name, skill in get_activated_skills(query).items():
            revision = str(skill.get('revision') or '')
            unique_skills.setdefault(revision, name)
        skip_probe = on_cache_miss and len(unique_skills) == 1
        references = {}
        for revision, name in unique_skills.items():
            receipt = await self.prepare_skill_artifact(context, name, revision, skip_probe=skip_probe)
            references[revision] = {'content_digest': receipt['content_digest']}
        return list(references.values())

    async def cleanup_run_files(self, query) -> None:
        """Release only the bound run's transient inbox/outbox/snapshot files."""
        from .runner import binding_for

        binding = binding_for(query, allow_closed=True)
        # Binding a paused VM alone creates no inbox, outbox or snapshot.
        # Never wake it just to delete directories this run could not have written.
        if not binding.needs_file_cleanup and not binding.import_scopes:
            return
        context = self._query_execution_context(query)

        async def clean_scopes():
            for scope in sorted({binding.io_scope, *binding.import_scopes}):
                await self.client.cleanup_run_files(
                    binding.session_id,
                    scope,
                    action_context=self._action_context(context),
                    expected_session_generation=binding.session_generation,
                )

        task = asyncio.create_task(clean_scopes())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 20
        interrupted = None
        while not task.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                task.cancel()
                task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
                if interrupted is not None:
                    raise interrupted
                raise BoxError('Timed out cleaning transient Box run files')
            try:
                # wait() leaves the child alive across repeated caller cancellation.
                await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError as exc:
                interrupted = exc
        if interrupted is not None:
            if not task.cancelled():
                task.exception()
            raise interrupted
        if task.cancelled():
            raise BoxError('Box run file cleanup was cancelled')
        task.result()

    def _managed_policy_payload(
        self,
        context: TenantContext,
        spec_payload: dict,
        *,
        trusted_artifact_mounts: list[dict] | None = None,
        workspace_credentials: bool = False,
        managed_assistant: bool = False,
    ) -> dict:
        """Reject tenant-owned policy fields and apply the Cloud hard policy.

        ``workspace_credentials`` marks a Cloud E2B sandbox that runs on the
        Workspace's own (BYO) E2B account. Those sandboxes keep the instance
        Box profile defaults for network and resources (the ``default`` profile
        allows network access); session, mount, timeout and quota policy still
        apply.
        """

        payload = dict(spec_payload)
        if payload.get('local_mounts'):
            raise BoxAdmissionError('Local host mounts are not supported')
        if payload.get('artifact_mounts'):
            raise BoxAdmissionError('Runtime artifact mounts must be composed by the Host')
        if payload.get('host_path') or payload.get('extra_mounts'):
            raise BoxAdmissionError('Host filesystem mounts are not supported')
        if trusted_artifact_mounts:
            from langbot_plugin.box.models import BoxArtifactMountSpec

            payload['artifact_mounts'] = [
                BoxArtifactMountSpec.model_validate(mount).model_dump(mode='json') for mount in trusted_artifact_mounts
            ]
        if not self._cloud_managed:
            payload.pop('credential_source', None)
            payload.pop('sandbox_config_revision', None)
            payload.pop('platform_connection_id', None)
            return payload
        policy = self._admission_policy
        if policy is None:
            raise BoxAdmissionError('Cloud Box sandbox admission policy is unavailable')

        forged_fields = {
            'plan',
            'subscription',
            'managed_sandbox',
            'entitlement',
            'entitlement_revision',
            'max_sessions',
            'max_managed_processes',
            'backend',
            'credential_source',
            'sandbox_config_revision',
            'platform_connection_id',
            'managed_assistant',
        }
        submitted_forged_fields = sorted(forged_fields.intersection(payload))
        if submitted_forged_fields:
            raise BoxAdmissionError(
                'Managed sandbox policy fields are host-controlled: ' + ', '.join(submitted_forged_fields)
            )

        submitted_session_id = str(payload.get('session_id', '') or '').strip()
        if (
            policy.required_backend == 'opensandbox'
            and not workspace_credentials
            and submitted_session_id == 'assistant'
        ):
            if not managed_assistant:
                raise BoxAdmissionError('The assistant session is reserved')
            payload['managed_assistant'] = True
        byo = workspace_credentials and 'e2b' in policy.workspace_backends
        submitted_network = str(getattr(payload.get('network'), 'value', payload.get('network', 'off')) or 'off')
        public = (
            managed_assistant
            and self.assistant_public_network
            and submitted_session_id == 'assistant'
            and submitted_network == 'on'
        )
        if submitted_network != 'off' and not byo and not public:
            raise BoxAdmissionError('Managed sandbox network access is disabled')
        submitted_mount_path = str(payload.get('mount_path', '/workspace') or '/workspace')
        if submitted_mount_path != '/workspace':
            raise BoxAdmissionError('Managed sandbox mount_path is runtime-owned')

        timeout = payload.get('timeout_sec', policy.max_timeout_sec)
        if isinstance(timeout, bool) or not isinstance(timeout, int):
            raise BoxValidationError('timeout_sec must be an integer')
        payload.update(
            {
                'session_id': submitted_session_id or policy.logical_session_id,
                'host_path': None,
                'mount_path': '/workspace',
                'extra_mounts': [],
                'persistent': True,
                'timeout_sec': min(timeout, policy.max_timeout_sec),
                'workspace_quota_mb': policy.workspace_quota_mb,
            }
        )
        if not byo:
            payload.update(
                {
                    'network': 'on' if public else 'off',
                    'cpus': policy.cpus,
                    'memory_mb': policy.memory_mb,
                    'pids_limit': policy.pids_limit,
                    'read_only_rootfs': policy.read_only_rootfs,
                }
            )
        return payload

    def _reject_cloud_managed_process(self) -> None:
        if self._cloud_managed:
            raise BoxAdmissionError('Managed processes are disabled for Cloud sandboxes')

    async def _recover_timed_out_binding(
        self, query: pipeline_query.Query, binding, *, retired_generation: str | None = None
    ) -> None:
        """Coalesce recoveries without taking the output lock held by file operations."""
        from .runner import acquire_run_session, binding_for

        run_id, session_id = binding.run_id, binding.session_id
        initial = binding.session_generation
        if retired_generation is None:
            if not initial or not binding.timed_out_reset:
                return
            source = initial
        else:
            source = retired_generation
            if not initial or (source != initial and not binding.is_timeout_recovery_ancestor(source, initial)):
                raise BoxValidationError('Box retirement does not match the bound generation')

        def current_turn():
            return getattr(query, '_agent_box_turn', None) or getattr(query, '_managed_box_turn', None)

        turn = current_turn()
        context = self._query_execution_context(query)

        def check_run():
            if (
                binding_for(query) is not binding
                or binding.run_id != run_id
                or binding.session_id != session_id
                or binding.outputs.closed
                or current_turn() is not turn
                or (turn is not None and (turn.closed or turn.run_id != run_id))
                or self._query_execution_context(query) != context
            ):
                raise BoxValidationError('The Box binding changed during timeout recovery')

        async with binding.recovery_lock:
            check_run()
            if getattr(query, '_sandbox_scope', None) is not None:
                raise BoxSessionNotFoundError('The shared sandbox expired. Restart the task.')
            execution_context = await self._validated_execution_context(context)
            check_run()
            old_generation = binding.session_generation
            if old_generation != source:
                if not old_generation or not binding.is_timeout_recovery_ancestor(source, old_generation):
                    raise BoxValidationError('The Box generation changed during timeout recovery')
                # A concurrent recovery may itself have timed out before the reply arrived.
                if not binding.timed_out_reset:
                    return
            reacquire_spec = {
                key: value
                for key, value in binding.spec.items()
                if key
                not in (
                    'backend',
                    'e2b_config',
                    'credential_source',
                    'expected_session_generation',
                    'recover_from_generation',
                )
            }
            reacquire_spec['session_id'] = session_id
            # A typed retirement rejection also confirms Runtime support.
            if binding.timeout_recovery_supported or retired_generation is not None:
                reacquire_spec['recover_from_generation'] = old_generation
            recreated = await acquire_run_session(
                self, execution_context, query, reacquire_spec, binding.spec.get('backend')
            )
            await self._validated_execution_context(execution_context)
            check_run()
            generation = recreated.get('session_generation')
            if (
                binding.session_generation != old_generation
                or recreated.get('session_id') != session_id
                or not isinstance(generation, str)
                or not generation.strip()
                or generation == old_generation
                or generation in binding.recovered_generations
                or (binding.backend_name is not None and recreated.get('backend_name') != binding.backend_name)
                or recreated.get('sandbox_config_revision') != binding.sandbox_config_revision
            ):
                raise BoxValidationError('Timeout recovery did not return a matching Box successor')
            binding.recovered_generations[old_generation] = generation
            binding.session_generation = generation
            binding.timed_out_reset = False

    async def execute_spec_payload(
        self,
        spec_payload: dict,
        query: pipeline_query.Query,
    ) -> dict:
        result = await self._execute_spec_payload_result(spec_payload, query)
        return self._serialize_result(result)

    async def _execute_spec_payload_result(
        self,
        spec_payload: dict,
        query: pipeline_query.Query,
        *,
        prepare_artifacts: bool = True,
    ) -> BoxExecutionResult:
        """Execute within the bound Workspace and preserve the raw result for file transfers."""
        timing_started = time.perf_counter()
        from .runner import binding_for

        binding = binding_for(query)
        if spec_payload.get('session_id') not in (None, '', binding.session_id):
            raise BoxValidationError('session_id must match the bound Box')
        run_id, session_id = binding.run_id, binding.session_id
        if binding.timed_out_reset and binding.session_generation is not None:
            await self._recover_timed_out_binding(query, binding)
        if not self._available:
            raise BoxError(
                'Box runtime is not available. Configure an available Box backend before using Box features.'
            )
        generation = binding.session_generation
        backend = binding.spec.get('backend')
        e2b_config = binding.spec.get('e2b_config')
        spec_payload = {**binding.spec, **spec_payload, 'session_id': binding.session_id}
        requested_timeout = spec_payload.get('timeout_sec')
        spec_payload.pop('expected_session_generation', None)
        spec_payload.pop('recover_from_generation', None)
        if generation is not None:
            spec_payload['expected_session_generation'] = generation
        spec_payload.pop('backend', None)
        spec_payload.pop('e2b_config', None)
        with perf.span('box.placement', run_id=binding.run_id):
            execution_context = await self._validated_execution_context(self._query_execution_context(query))
        placement_ms = (time.perf_counter() - timing_started) * 1000
        artifact_mounts = []
        if prepare_artifacts:
            from ..provider.tools.loaders.skill import get_activated_skills

            revisions = dict.fromkeys(
                str(skill.get('revision') or '') for skill in get_activated_skills(query).values()
            )
            if '' in revisions:
                raise BoxValidationError('Runtime artifacts require an explicit pinned revision')
            artifact_mounts = [{'content_digest': revision} for revision in revisions]
        selected = await self.resolve_workspace_selection(execution_context) if self._cloud_managed else None
        spec_payload = self._managed_policy_payload(
            execution_context,
            spec_payload,
            trusted_artifact_mounts=artifact_mounts,
            workspace_credentials=selected is not None and selected.credential_source == 'workspace',
            managed_assistant=getattr(query, '_managed_assistant', False) is True,
        )
        limits_selection = getattr(query, '_sandbox_limits', {}) or {}
        if selected is not None:
            await self._require_validated_workspace_sandbox(
                execution_context, selected, may_create=binding.session_generation is None
            )
            spec_payload = self._workspace_backend_payload(spec_payload, selected)
            limits_selection = selected.limits
        else:
            if backend is not None:
                spec_payload['backend'] = backend
            if e2b_config is not None:
                spec_payload['e2b_config'] = e2b_config
                spec_payload['credential_source'] = 'workspace'
            spec_payload = self._apply_workspace_limits(spec_payload, limits_selection)
        workspace_timeout = (limits_selection.get('config') or {}).get('timeout_sec')
        try:
            spec = self.build_spec(spec_payload, max_timeout_sec=workspace_timeout)
        except BoxError as exc:
            self._record_error(exc, query)
            raise
        await self._sync_runtime_max_sessions(spec.workspace_max_sessions)
        session_ref = hashlib.sha256(generation.encode()).hexdigest()[:16] if generation else None
        self.ap.logger.info(
            'LangBot Box request: '
            f'query_id={query.query_id} session_ref={session_ref} '
            f'requested_timeout_sec={requested_timeout if type(requested_timeout) is int else None} '
            f'workspace_timeout_sec={workspace_timeout} '
            f'policy_max_timeout_sec={self._admission_policy.max_timeout_sec if self._admission_policy else None} '
            f'spec={json.dumps(self._summarize_spec(spec), ensure_ascii=False)}'
        )
        telemetry_features.increment(self.ap, 'sandbox', 'execs', query=query)
        prepare_ms = (time.perf_counter() - timing_started) * 1000
        rpc_started = time.perf_counter()
        artifact_prepare_ms = 0.0
        artifact_cache_miss = False
        # Mark before sending: even a lost RPC reply can leave files behind.
        binding.needs_file_cleanup = True
        action_context = self._action_context(execution_context)

        async def execute_once():
            nonlocal artifact_cache_miss, artifact_prepare_ms
            try:
                with perf.span('box.client', run_id=binding.run_id):
                    return await self.client.execute(
                        spec,
                        action_context=action_context,
                    )
            except BoxError as exc:
                if not artifact_mounts:
                    raise
                from langbot_plugin.box.errors import BoxArtifactNotPreparedError

                if not isinstance(exc, BoxArtifactNotPreparedError):
                    raise
                artifact_cache_miss = True
                artifact_prepare_started = time.perf_counter()
                with perf.span('box.artifacts', run_id=binding.run_id):
                    await self.prepare_execution_artifacts(query, execution_context, on_cache_miss=True)
                artifact_prepare_ms = (time.perf_counter() - artifact_prepare_started) * 1000
                with perf.span('box.client', run_id=binding.run_id, operation='retry'):
                    return await self.client.execute(spec, action_context=action_context)

        try:
            try:
                result = await execute_once()
            except BoxSessionRetiredByTimeoutError as exc:
                # Only this pre-execution rejection is safe to retry, and only once.
                if (
                    not generation
                    or exc.retired_generation != generation
                    or not binding.session_generation
                    or (
                        binding.session_generation != generation
                        and not binding.is_timeout_recovery_ancestor(generation, binding.session_generation)
                    )
                    or binding_for(query) is not binding
                    or (binding.run_id, binding.session_id) != (run_id, session_id)
                    or self._query_execution_context(query) != execution_context
                ):
                    raise
                await self._recover_timed_out_binding(query, binding, retired_generation=generation)
                generation = binding.session_generation
                spec = spec.model_copy(update={'expected_session_generation': generation})
                result = await execute_once()
            rpc_ms = (time.perf_counter() - rpc_started) * 1000
            # A placement may be cut over while a long-running sandbox call is
            # in flight.  Never accept a result produced by the superseded
            # generation.  Runtime-side generation fencing prevents new work;
            # this second Core check closes the response race.
            post_started = time.perf_counter()
            with perf.span('box.revalidate', run_id=binding.run_id):
                await self._validated_execution_context(execution_context)
        except BoxError as exc:
            self._record_error(exc, query)
            if isinstance(exc, (BoxQueueFullError, BoxQueueTimeoutError)):
                from ..i18n import t

                raise type(exc)(t('Sandbox is busy; try again later.')) from exc
            raise
        post_ms = (time.perf_counter() - post_started) * 1000
        self.ap.logger.info(
            'box_execute_timing '
            f'query_id={query.query_id} session_id={spec.session_id} '
            f'placement_ms={placement_ms:.3f} prepare_ms={prepare_ms:.3f} '
            f'rpc_ms={rpc_ms:.3f} post_ms={post_ms:.3f} '
            f'artifact_prepare_ms={artifact_prepare_ms:.3f} '
            f'artifact_cache_miss={artifact_cache_miss} '
            f'total_ms={(time.perf_counter() - timing_started) * 1000:.3f}'
        )
        self.ap.logger.info(
            'LangBot Box result: '
            f'query_id={query.query_id} '
            f'summary={json.dumps(self._summarize_result(result), ensure_ascii=False)}'
        )
        if result.status == BoxExecutionStatus.TIMED_OUT and binding.session_generation == generation:
            binding.timed_out_reset = True
        if not result.ok:
            telemetry_features.increment(self.ap, 'sandbox', 'errors', query=query)
        return result

    def resolve_box_session_id(self, query: pipeline_query.Query) -> str:
        """Use the Box explicitly bound by the current Runner invocation."""
        from .runner import binding_for

        return binding_for(query).session_id

    async def execute_tool(
        self,
        parameters: dict,
        query: pipeline_query.Query,
    ) -> dict:
        """Execute an agent-facing ``exec`` tool call.

        Translates the agent-facing ``command`` field to the internal
        ``BoxSpec.cmd`` field and injects the session id from the query.
        """
        spec_payload: dict = {'cmd': parameters['command']}

        # Pass through allowed agent-facing fields
        for key in ('workdir', 'timeout_sec', 'env'):
            if key in parameters:
                spec_payload[key] = parameters[key]

        # Inject context the agent must not control
        spec_payload.setdefault('session_id', self.resolve_box_session_id(query))

        return await self.execute_spec_payload(spec_payload, query)

    async def _cleanup_ephemeral_session(
        self,
        session_id: str,
        action_context: ActionContext,
        *,
        expected_generation: str | None = None,
        timeout_sec: float = 15.0,
        require_confirmation: bool = False,
    ) -> asyncio.CancelledError | None:
        async def cleanup() -> None:
            if expected_generation is not None:
                current = await self.client.get_session(session_id, action_context=action_context)
                if current.get('session_generation') != expected_generation:
                    return
            await self.client.delete_session(session_id, action_context=action_context)

        deferred_cancel: asyncio.CancelledError | None = None
        deadline = asyncio.get_running_loop().time() + timeout_sec
        task = asyncio.create_task(cleanup())
        try:
            while not task.done():
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    task.cancel()
                    task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
                    raise TimeoutError('ephemeral session cleanup timed out')
                try:
                    await asyncio.wait({task}, timeout=remaining)
                except asyncio.CancelledError as exc:
                    deferred_cancel = exc
            if task.cancelled():
                raise RuntimeError('ephemeral session cleanup task was cancelled')
            task.result()
        except BoxSessionNotFoundError:
            return deferred_cancel
        except Exception as exc:
            logger = getattr(self.ap, 'logger', None)
            if logger is not None:
                logger.warning(f'Failed to clean up ephemeral Box session {session_id}: {type(exc).__name__}')
            if require_confirmation and deferred_cancel is None:
                raise BoxError('Box session cleanup was not confirmed') from None
        return deferred_cancel

    async def release_workflow_sandbox(self, context: TenantContext, shared_sandbox: SharedSandbox) -> None:
        """Release only a run's own temporary session. Scheduled groups survive the run."""
        if not shared_sandbox.scope.startswith('workflow-') or shared_sandbox.receipt is None:
            return
        shared_sandbox.require_workspace(require_workspace_uuid(context))
        session_id, generation = shared_sandbox.receipt
        try:
            execution_context = await self._validated_execution_context(context)
        except Exception as exc:
            self.ap.logger.warning(f'Failed to validate workflow Box cleanup: {type(exc).__name__}')
            return
        deferred_cancel = await self._cleanup_ephemeral_session(
            session_id, self._action_context(execution_context), expected_generation=generation
        )
        if deferred_cancel is not None:
            raise deferred_cancel

    async def execute_in_context(
        self,
        context: TenantContext,
        spec_payload: dict,
        *,
        selected_backend: str | None = None,
        selected_e2b_config: dict | None = None,
        selected_limits: dict | None = None,
        ephemeral: bool = False,
        shared_sandbox: SharedSandbox | None = None,
        require_cleanup: bool = False,
        on_session_resolved: Callable[[str], None] | None = None,
    ) -> BoxExecutionResult:
        """Execute trusted internal Box work inside one Workspace namespace."""

        raw_payload = dict(spec_payload)
        if shared_sandbox is not None:
            shared_sandbox.require_workspace(require_workspace_uuid(context))
            identity_fields = {
                'session_id',
                'expected_session_generation',
                'durable_workspace',
                'durable_turn_id',
                'managed_turn_id',
            }
            if ephemeral or identity_fields.intersection(raw_payload):
                raise BoxValidationError('Shared execution must use its own sandbox identity')
            raw_payload['session_id'] = shared_sandbox.scope
        if ephemeral:
            if raw_payload.get('session_id'):
                raise BoxValidationError('Ephemeral execution allocates its own session_id')
            if raw_payload.get('durable_workspace'):
                raise BoxValidationError('Ephemeral execution cannot target a durable workspace')
            if not self._cloud_managed:
                raw_payload['session_id'] = str(uuid.uuid4())

        execution_context = await self._validated_execution_context(context)
        selected = await self._execution_selection(
            execution_context, selected_backend, selected_e2b_config, selected_limits
        )
        payload = self._managed_policy_payload(
            execution_context, raw_payload, workspace_credentials=selected.credential_source == 'workspace'
        )
        grant = await self._require_validated_workspace_sandbox(execution_context, selected, may_create=True)
        if shared_sandbox is not None and self._cloud_managed and not (grant and grant.custom_scope):
            raise BoxValidationError('Isolated sandbox scopes are unavailable on this plan')
        payload = self._workspace_backend_payload(payload, selected)
        workspace_timeout = (selected.limits.get('config') or {}).get('timeout_sec')
        spec = self.build_spec(payload, max_timeout_sec=workspace_timeout)
        await self._sync_runtime_max_sessions(spec.workspace_max_sessions)
        action_context = self._action_context(execution_context)
        if shared_sandbox is not None:
            # Acquire before the first command so even that command is generation-fenced.
            receipt = shared_sandbox.receipt
            if receipt is None:
                session = await self.client.create_session(spec, action_context=action_context)
                receipt = shared_sandbox.pin(session)
            if receipt[0] != spec.session_id:
                raise BoxSessionNotFoundError('The shared sandbox configuration changed. Restart the task.')
            spec = spec.model_copy(update={'expected_session_generation': receipt[1]})
        if on_session_resolved is not None:
            on_session_resolved(spec.session_id)
        try:
            result = await self.client.execute(spec, action_context=action_context)
        finally:
            if ephemeral and not self._cloud_managed:
                deferred_cancel = await self._cleanup_ephemeral_session(
                    spec.session_id, action_context, require_confirmation=require_cleanup
                )
                if deferred_cancel is not None:
                    raise deferred_cancel
        await self._validated_execution_context(execution_context)
        return result

    # ── Attachment passthrough (inbound / outbound) ──────────────────
    #
    # IM/webchat attachments (images, voices, files) are uploaded into the
    # sandbox over authenticated Box RPC (``/workspace/inbox/<io_scope>/``).
    # Explicitly selected output files are downloaded over Box RPC and
    # registered as run-scoped artifacts.

    INBOX_MOUNT_DIR = '/workspace/inbox'
    OUTBOX_MOUNT_DIR = '/workspace/outbox'
    INBOX_SUBDIR = 'inbox'
    OUTBOX_SUBDIR = 'outbox'
    # Hard cap on a single attachment. The HTTP upload endpoints already cap
    # uploads at 10MiB; keep parity.
    _ATTACHMENT_MAX_BYTES = 10 * _MIB
    _ATTACHMENT_MAX_FILES = 20
    _ATTACHMENT_MAX_TOTAL_BYTES = 50 * _MIB

    def _attachment_query_key(self, query: pipeline_query.Query) -> str:
        binding = getattr(query, '_box_binding', None)
        if binding is not None:
            return binding.io_scope
        query_uuid = str(getattr(query, 'query_uuid', '') or '').strip()
        if query_uuid:
            if query_uuid in {'.', '..'} or '/' in query_uuid or '\\' in query_uuid or '\x00' in query_uuid:
                raise BoxValidationError('Query attachment identity is invalid')
            return query_uuid
        if self._cloud_managed:
            raise BoxValidationError('Cloud attachment transfer requires query_uuid')
        return str(query.query_id)

    @staticmethod
    def _sanitize_attachment_name(name: str, fallback: str) -> str:
        """Reduce an arbitrary attachment name to a safe basename.

        Strips directory separators and parent refs so a crafted file name
        can never escape the inbox/outbox directory.
        """
        base = os.path.basename(str(name or '').replace('\\', '/').strip())
        base = base.lstrip('.') or ''
        # Drop anything that is not a conservative filename charset.
        cleaned = ''.join(c for c in base if c.isalnum() or c in ('.', '_', '-', ' ')).strip()
        cleaned = cleaned.replace(' ', '_')
        return cleaned or fallback

    @staticmethod
    async def _component_to_bytes(component, adapter=None) -> tuple[bytes, str] | None:
        """Best-effort extraction of (bytes, mime) from a platform component.

        Handles base64, http(s) url and local path sources. Returns None when
        no payload can be resolved.
        """
        from ..agent.runner.input_media import read_component_bytes

        return await read_component_bytes(component, max_bytes=BoxService._ATTACHMENT_MAX_BYTES, adapter=adapter)

    async def _write_files_into_sandbox(
        self,
        query: pipeline_query.Query,
        subdir: str,
        target_mount_dir: str,
        files: list[tuple[str, bytes]],
    ) -> list[str]:
        """Write *files* (name, bytes) into the per-query sandbox directory via Box RPC."""
        if not files:
            return []
        return await self._write_files_network(query, target_mount_dir, files)

    async def _write_files_network(self, query, target_dir, files):
        from .runner import binding_for

        binding = binding_for(query)
        if (
            len(files) > self._ATTACHMENT_MAX_FILES
            or sum(len(data) for _, data in files) > self._ATTACHMENT_MAX_TOTAL_BYTES
        ):
            raise BoxValidationError('Input attachments exceed the file count or total size limit')
        names = [_validate_filename_component(name) for name, _ in files]
        if len(set(names)) != len(names):
            raise BoxValidationError('Input attachment filenames must be unique within a batch')
        if any(len(data) > self._ATTACHMENT_MAX_BYTES for _, data in files):
            raise BoxValidationError('Input attachment exceeds the per-file size limit')
        context = await self.require_workspace_sandbox(self._query_execution_context(query))
        written = []
        try:
            for name, data in files:
                path = f'{target_dir}/{name}'
                written.append(path)
                binding.needs_file_cleanup = True
                await self.client.upload_file(
                    binding.session_id,
                    path,
                    data,
                    action_context=self._action_context(context),
                    expected_session_generation=binding.session_generation,
                )
            await self._validated_execution_context(context)
            return written
        except BaseException:
            if written:
                from .selected_files import selected_files_script

                digests = {f'{target_dir}/{name}': hashlib.sha256(data).hexdigest() for name, data in files}
                script = selected_files_script(
                    written,
                    max_file_bytes=self._ATTACHMENT_MAX_BYTES,
                    max_total_bytes=self._ATTACHMENT_MAX_TOTAL_BYTES,
                    cleanup=digests,
                )
                await self._cleanup_network_script(query, script, 'incomplete attachment batch')
            raise

    async def _execute_file_script(self, query, script, *, prepare_artifacts: bool = True):
        return await self._execute_spec_payload_result(
            {
                'cmd': f"python3 - <<'LBPY'\n{script}\nLBPY",
                'timeout_sec': 30,
                'session_id': self.resolve_box_session_id(query),
            },
            query,
            prepare_artifacts=prepare_artifacts,
        )

    async def _cleanup_network_script(self, query, script, subject):
        cleanup = asyncio.create_task(self._execute_file_script(query, script, prepare_artifacts=False))
        interrupted = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                interrupted = True
            except Exception:
                break
        if cleanup.cancelled() or cleanup.exception() is not None or not cleanup.result().ok:
            self.ap.logger.warning(f'Failed to clean network {subject}')
        if interrupted:
            raise asyncio.CancelledError

    async def _file_metadata(self, query, script, paths=None):
        result = await self._execute_file_script(query, script)
        if not result.ok:
            failure = script_export_error(
                result.stderr or '',
                result.exit_code,
                {
                    'file_bytes': self._ATTACHMENT_MAX_BYTES,
                    'collection_bytes': self._ATTACHMENT_MAX_TOTAL_BYTES,
                    'file_count': self._ATTACHMENT_MAX_FILES,
                    'depth': 8,
                    'entries': 512,
                    'directories': 64,
                },
                selected_paths=paths,
            )
            raise failure or BoxValidationError(
                f'Failed to prepare sandbox files (exit code {result.exit_code}); no files were accepted by this attempt: '
                f'{(result.stderr or "")[-4000:]}'
            )
        failure = transport_export_error(result.stdout)
        if failure is not None:
            raise failure
        try:
            result = json.loads(result.stdout)
            if not isinstance(result, list) or len(result) > self._ATTACHMENT_MAX_FILES:
                raise ValueError('Invalid file list')
            return result
        except (TypeError, ValueError) as exc:
            raise export_error('invalid_response') from exc

    async def _read_selected_files_network(self, query, paths):
        from .selected_files import selected_files_script, selected_files_cleanup_script

        if not paths:
            return []
        context = await self.require_workspace_sandbox(self._query_execution_context(query))
        binding = getattr(query, '_box_binding', None)
        if (
            binding is not None
            and self.build_spec({'session_id': binding.session_id, **binding.spec}).host_path_mode
            == BoxHostMountMode.READ_ONLY
        ):
            raise BoxValidationError(
                'Network export requires a writable workspace for temporary snapshots; use a writable profile'
            )
        root = (
            '/workspace/.langbot-snapshots/'
            + self._attachment_query_key(query)
            + '/.langbot-export-'
            + uuid.uuid4().hex
        )
        script = selected_files_script(
            paths,
            max_file_bytes=self._ATTACHMENT_MAX_BYTES,
            max_total_bytes=self._ATTACHMENT_MAX_TOTAL_BYTES,
            snapshot_root=root,
        )
        try:
            preparation = asyncio.create_task(self._file_metadata(query, script, paths))
            try:
                metadata = await asyncio.shield(preparation)
            except asyncio.CancelledError:
                while not preparation.done():
                    try:
                        await asyncio.shield(preparation)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not preparation.cancelled():
                    preparation.exception()
                raise
            if len(metadata) != len(paths):
                raise export_error('invalid_response')
            entries = []
            total = 0
            for index, (source_path, item) in enumerate(zip(paths, metadata, strict=True)):
                if not isinstance(item, dict) or type(item.get('index')) is not int or item['index'] != index:
                    raise export_error('invalid_response')
                snapshot_path = item.get('snapshot_path')
                if not isinstance(snapshot_path, str) or posixpath.basename(
                    posixpath.dirname(snapshot_path)
                ) != posixpath.basename(root):
                    raise export_error('invalid_response')
                filename = posixpath.basename(snapshot_path)
                if not re.fullmatch(r'[0-9a-f]{32}[.]bin', filename):
                    raise export_error('invalid_response')
                size = item.get('size')
                if type(size) is not int or size < 0 or size > self._ATTACHMENT_MAX_BYTES:
                    raise export_error('invalid_response')
                total += size
                if total > self._ATTACHMENT_MAX_TOTAL_BYTES:
                    raise export_error('invalid_response')
                content = await self.client.download_file(
                    self.resolve_box_session_id(query),
                    root + '/' + filename,
                    action_context=self._action_context(context),
                    expected_session_generation=binding.session_generation,
                )
                digest = hashlib.sha256(content).hexdigest()
                if len(content) != size or digest != item.get('sha256'):
                    raise export_error('invalid_response')
                entries.append({'name': source_path, 'content': content, 'digest': digest})
            await self._validated_execution_context(context)
            return entries
        finally:
            await self._cleanup_network_script(query, selected_files_cleanup_script(root), 'export snapshot')

    async def export_skill_draft(self, query, sandbox_path: str) -> bytes:
        from .runner import binding_for

        binding = binding_for(query)
        if (
            not isinstance(sandbox_path, str)
            or '\\' in sandbox_path
            or '\x00' in sandbox_path
            or posixpath.normpath(sandbox_path) != sandbox_path
            or (sandbox_path != '/workspace' and not sandbox_path.startswith('/workspace/'))
        ):
            raise BoxValidationError('Skill draft path must be a normalized absolute path under /workspace')
        context = await self.require_workspace_sandbox(self._query_execution_context(query))
        if (
            self.build_spec({'session_id': binding.session_id, **binding.spec}).host_path_mode
            == BoxHostMountMode.READ_ONLY
        ):
            raise BoxValidationError('Network Skill draft export requires a writable workspace')
        content = await self.client.download_file(
            self.resolve_box_session_id(query),
            sandbox_path,
            action_context=self._action_context(context),
            directory_archive=True,
            expected_session_generation=binding.session_generation,
        )
        if len(content) > 20 * _MIB:
            raise BoxValidationError('Skill draft archive exceeds the size limit (20 MiB)')
        await self._validated_execution_context(context)
        return content

    async def materialize_inbound_attachments(
        self, query: pipeline_query.Query, *, resolved: tuple[object, bytes] | None = None
    ) -> list[dict]:
        """Persist message-chain attachments into the sandbox inbox.

        Returns a list of ``{path, name, type, size}`` describing what was
        written, so the runner can tell the LLM the exact in-sandbox paths.
        Returns ``[]`` when sandbox is unavailable or there are no attachments.
        """
        if not self._available:
            return []
        if self._cloud_managed:
            await self.require_workspace_sandbox(self._query_execution_context(query))

        import langbot_plugin.api.entities.builtin.platform.message as platform_message

        message_chain = [resolved[0]] if resolved is not None else getattr(query, 'message_chain', None)
        if not message_chain:
            return []

        type_map = [
            (platform_message.Image, 'Image', 'image', 'png'),
            (platform_message.Voice, 'Voice', 'voice', 'wav'),
            (platform_message.File, 'File', 'file', 'bin'),
        ]

        pending: list[tuple[str, bytes]] = []
        descriptors: list[dict] = []
        index = 0
        for component in message_chain:
            matched = None
            for cls, kind, prefix, default_ext in type_map:
                if isinstance(component, cls):
                    matched = (kind, prefix, default_ext)
                    break
            if matched is None:
                continue
            kind, prefix, default_ext = matched

            if resolved is not None:
                data = resolved[1]
            else:
                payload = await self._component_to_bytes(component, getattr(query, 'adapter', None))
                if payload is None:
                    continue
                data, _mime = payload
            if not data or len(data) > self._ATTACHMENT_MAX_BYTES:
                continue

            index += 1
            raw_name = getattr(component, 'name', None) or f'{prefix}_{index}.{default_ext}'
            safe_name = self._sanitize_attachment_name(raw_name, f'{prefix}_{index}.{default_ext}')
            pending.append((safe_name, data))
            descriptors.append(
                {
                    'name': safe_name,
                    'type': kind,
                    'size': len(data),
                }
            )

        if not pending:
            return []

        query_key = self._attachment_query_key(query)
        target_dir = f'{self.INBOX_MOUNT_DIR}/{query_key}'
        written = await self._write_files_into_sandbox(query, self.INBOX_SUBDIR, target_dir, pending)
        written_basenames = {os.path.basename(p) for p in written}

        result: list[dict] = []
        for desc in descriptors:
            if desc['name'] in written_basenames:
                desc['path'] = f'{target_dir}/{desc["name"]}'
                result.append(desc)
        if result:
            self.ap.logger.info(
                f'Materialized {len(result)} inbound attachment(s) into sandbox: '
                f'query_id={query.query_id} dir={target_dir}'
            )
        return result

    async def collect_selected_files(self, query, paths):
        if not self._available:
            raise BoxError('Box runtime is not available')
        entries = await self._read_selected_files_network(query, paths)
        if len(entries) != len(paths) or {e['name'] for e in entries} != set(paths):
            raise BoxValidationError('Incomplete selected file export; files were retained')
        return self._classify_outbound_entries(entries, include_source_path=True)

    async def clear_selected_files(self, query, items):
        from .selected_files import selected_files_script

        digests = {
            item['_outbox_path']: (
                item['digest']
                if 'content' in item
                else hashlib.sha256(base64.b64decode(item['base64'].split(';base64,')[-1])).hexdigest()
            )
            for item in items
        }
        script = selected_files_script(
            list(digests),
            max_file_bytes=self._ATTACHMENT_MAX_BYTES,
            max_total_bytes=self._ATTACHMENT_MAX_TOTAL_BYTES,
            cleanup=digests,
        )
        result = await self._execute_spec_payload_result(
            {
                'cmd': f"python3 - <<'LBPY'\n{script}\nLBPY",
                'timeout_sec': 120,
                'session_id': self.resolve_box_session_id(query),
            },
            query,
        )
        return None if result.ok else 'Files accepted, but cleanup failed; do not repeat delivery.'

    @staticmethod
    def _classify_outbound_entries(entries: list[dict], *, include_source_path: bool = False) -> list[dict]:
        """Classify outbox files into Image/Voice/File component descriptors."""
        image_exts = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'}
        voice_exts = {'wav', 'mp3', 'silk', 'amr', 'ogg', 'm4a', 'aac'}
        mime_by_ext = {
            'png': 'image/png',
            'jpg': 'image/jpeg',
            'jpeg': 'image/jpeg',
            'gif': 'image/gif',
            'webp': 'image/webp',
            'bmp': 'image/bmp',
        }
        attachments: list[dict] = []
        for entry in entries or []:
            name = str(entry.get('name', '') or '')
            b64 = entry.get('b64')
            content = entry.get('content')
            if not name or (not isinstance(b64, str) and not isinstance(content, bytes)):
                continue
            ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
            base_name = os.path.basename(name)
            if ext in image_exts:
                kind, mime = 'Image', mime_by_ext.get(ext, 'image/png')
            elif ext in voice_exts:
                kind, mime = 'Voice', f'audio/{ext}'
            else:
                kind, mime = 'File', None
            item = {'type': kind, 'name': base_name}
            if isinstance(content, bytes):
                item.update(
                    content=content,
                    digest=entry['digest'],
                    mime_type=mime or mimetypes.guess_type(base_name)[0] or 'application/octet-stream',
                )
            else:
                item['base64'] = f'data:{mime};base64,{b64}' if mime else b64
            if include_source_path:
                item['_outbox_path'] = name
            attachments.append(item)
        return attachments

    async def shutdown(self):
        if self._closing:
            return
        self._closing = True
        self._connection_epoch += 1
        self._runtime_backend_info = None
        reconnect_task = self._reconnect_task
        self._reconnect_task = None
        if reconnect_task is not None and reconnect_task is not asyncio.current_task():
            reconnect_task.cancel()
            await asyncio.gather(reconnect_task, return_exceptions=True)
        usage_task = self._usage_report_task
        self._usage_report_task = None
        if usage_task is not None and usage_task is not asyncio.current_task():
            usage_task.cancel()
            await asyncio.gather(usage_task, return_exceptions=True)
        if self._available and self._billing.ready:
            try:
                await self.client.finalize_usage()
            except Exception as exc:
                self.ap.logger.warning(f'Cloud sandbox finalization failed ({type(exc).__name__})')
            try:
                async with asyncio.timeout(15):
                    await self.flush_cloud_sandbox_usage()
            except Exception as exc:
                self.ap.logger.warning(f'Unconfirmed sandbox usage retained for retry ({type(exc).__name__})')
        self._available = False
        # The runtime may already be offline. A failed best-effort SHUTDOWN RPC
        # must not prevent us from cancelling transports and reaping children.
        with contextlib.suppress(Exception):
            await self.client.shutdown()
        if self._runtime_connector is not None:
            await self._runtime_connector.aclose()

    def dispose(self):
        loop = getattr(self.ap, 'event_loop', None)
        if loop is not None and not loop.is_closed() and (self._shutdown_task is None or self._shutdown_task.done()):
            self._shutdown_task = loop.create_task(self.shutdown())
        elif self._runtime_connector is not None:
            self._runtime_connector.dispose()

    async def get_sessions(self, context: TenantContext) -> list[dict]:
        if not self._enabled:
            if self.managed_admission_required:
                await self.require_workspace_sandbox(context)
            return []
        execution_context = await self.require_workspace_sandbox(context)
        if not self._available:
            raise BoxRuntimeUnavailableError('Sandbox is unavailable; inspect sandbox status')
        return await self.client.get_sessions(action_context=self._action_context(execution_context))

    async def get_storage_analysis(self, context: TenantContext) -> dict:
        """Return Workspace-scoped storage measured by the Box Runtime."""

        if not self._enabled:
            raise BoxError('Box runtime is disabled')
        if not self._available:
            raise BoxError(self._connector_error or 'Box runtime is not available')
        execution_context = await self._validated_execution_context(context)
        return await self.client.get_storage_analysis(action_context=self._action_context(execution_context))

    def build_spec(self, spec_payload: dict, *, max_timeout_sec: int | None = None) -> BoxSpec:
        spec_payload = dict(spec_payload)
        if spec_payload.get('host_path') or spec_payload.get('extra_mounts') or spec_payload.get('local_mounts'):
            raise BoxValidationError('Host filesystem mounts are not supported')
        spec_payload.setdefault('env', {})
        if self.default_env:
            merged_env = dict(self.default_env)
            merged_env.update(spec_payload.get('env') or {})
            spec_payload['env'] = merged_env

        configured_defaults = self.configured_workspace_limit_defaults()
        caps = self.workspace_limit_caps()
        if (configured_defaults or caps) and 'backend' not in BoxSpec.model_fields:
            raise BoxValidationError('Workspace sandbox limits require an upgraded Box SDK and Runtime')

        if not self._cloud_managed:
            for key, value in configured_defaults.items():
                if key in self.profile.locked:
                    continue
                if key == 'max_sessions':
                    spec_payload.setdefault('workspace_max_sessions', value)
                elif key == 'workspace_quota_mb':
                    if spec_payload.get('workspace_quota_mb') in (None, ''):
                        spec_payload['workspace_quota_mb'] = value
                else:
                    spec_payload.setdefault(key, value)

        if spec_payload.get('workspace_quota_mb') in (None, '') and self.workspace_quota_mb is not None:
            spec_payload['workspace_quota_mb'] = self.workspace_quota_mb

        self._backend_policy.apply_defaults(spec_payload, self.profile, self.custom_image)

        effective_max_timeout = max(
            self.profile.max_timeout_sec,
            configured_defaults.get('timeout_sec') or 0,
            max_timeout_sec or 0,
        )
        self._apply_profile(spec_payload, max_timeout_sec=effective_max_timeout)
        try:
            spec = BoxSpec.model_validate(spec_payload)
        except pydantic.ValidationError as exc:
            first_error = exc.errors()[0]
            raise BoxValidationError(first_error.get('msg', 'invalid box arguments')) from None

        return self._backend_policy.apply_limits(spec, self.profile, caps)

    async def resolve_workspace_selection(self, context: TenantContext) -> WorkspaceSandboxSelection:
        from .settings import get_settings

        timing_started = time.perf_counter()
        saved = await get_settings(self.ap, require_workspace_uuid(context))
        settings_ms = (time.perf_counter() - timing_started) * 1000
        if 'backend' not in BoxSpec.model_fields:
            if any(saved.values()):
                raise BoxValidationError('Workspace sandbox settings require an upgraded Box SDK and Runtime')
            return self._selection(None, {}, {})
        backend = self._admission_policy.required_backend if self._admission_policy else saved['backend']
        backend_info_ms = 0.0
        backend_cache_hit = False
        if backend is None and self._available:
            epoch = self._connection_epoch
            async with self._runtime_backend_info_lock:
                if epoch != self._connection_epoch:
                    raise BoxRuntimeUnavailableError('Box runtime disconnected during backend selection')
                if self._runtime_backend_info is None:
                    backend_started = time.perf_counter()
                    backend_info = await self.client.get_backend_info()
                    backend_info_ms = (time.perf_counter() - backend_started) * 1000
                    if epoch != self._connection_epoch or not self._available:
                        raise BoxRuntimeUnavailableError('Box runtime disconnected during backend selection')
                    self._sync_runtime_backend_info(backend_info)
                else:
                    backend_info = self._runtime_backend_info
                    backend_cache_hit = True
            backend = backend_info.get('name')
        self.ap.logger.info(
            'box_selection_timing '
            f'workspace_uuid={require_workspace_uuid(context)} '
            f'settings_ms={settings_ms:.3f} backend_info_ms={backend_info_ms:.3f} '
            f'backend_cache_hit={backend_cache_hit} '
            f'total_ms={(time.perf_counter() - timing_started) * 1000:.3f}'
        )
        return self._saved_selection(backend, saved)

    def _requires_platform_choice(self, backend, saved: dict) -> bool:
        # A deployment switch must not silently turn a Workspace's own
        # provider account into a charge against the Workspace owner.
        provider = PLATFORM_BACKENDS.get(backend)
        return bool(
            self._cloud_managed
            and provider is not None
            and provider.platform_only
            and saved.get('backend') != backend
            and saved.get('e2b_source') != 'platform'
            and (saved.get('e2b') or saved.get('e2b_source') == 'workspace')
        )

    def _saved_selection(self, backend, saved: dict) -> WorkspaceSandboxSelection:
        if self._uses_workspace_e2b(saved):
            backend = 'e2b'
        if self._requires_platform_choice(backend, saved):
            raise BoxAdmissionError('Select the platform sandbox in Workspace settings before using paid compute')
        e2b = None if saved.get('e2b_source') == 'platform' else saved.get('e2b')
        return self._selection(backend, e2b, saved.get('limits'))

    def _selection(self, backend, e2b, limits) -> WorkspaceSandboxSelection:
        source = 'none'
        platform = None
        config = None
        revision = None
        if backend == 'e2b' and e2b:
            model = self._validate_workspace_e2b(e2b['config'])
            config = MappingProxyType(model.model_dump())
            revision = e2b['revision']
            source = 'workspace'
        elif self._cloud_managed and (platform := self._billing.offer(backend)) is not None:
            source = 'platform'
        elif backend == 'e2b' and str(self._deployment_e2b_config().get('api_key') or '').strip():
            source = 'deployment'
        limits = {**limits, 'config': MappingProxyType(dict(limits['config']))} if limits else {}
        return WorkspaceSandboxSelection(backend, source, revision, config, MappingProxyType(limits), platform)

    async def _execution_selection(self, context, backend, e2b, limits) -> WorkspaceSandboxSelection:
        # Cloud must admit and execute using the current server-owned settings.
        if self._cloud_managed:
            return await self.resolve_workspace_selection(context)
        if backend is None or limits is None or (backend == 'e2b' and e2b is None):
            saved = await self.resolve_workspace_selection(context)
            backend = backend or saved['backend']
            e2b = saved['e2b'] if e2b is None else e2b
            limits = saved.get('limits', {}) if limits is None else limits
        return self._selection(backend, e2b, limits)

    async def resolve_workspace_backend(self, context: TenantContext) -> str | None:
        return (await self.resolve_workspace_selection(context))['backend']

    def _deployment_e2b_config(self) -> dict:
        config = get_box_config(self.ap).get('e2b') or {}
        return {
            'api_url': os.getenv('E2B_API_URL') or config.get('api_url', ''),
            'sandbox_url': os.getenv('E2B_SANDBOX_URL') or config.get('sandbox_url', ''),
            'api_key': os.getenv('E2B_API_KEY') or config.get('api_key', ''),
            'template': config.get('template') or 'base',
        }

    @property
    def allows_workspace_e2b(self) -> bool:
        return (
            self._cloud_managed
            and self._admission_policy is not None
            and 'e2b' in self._admission_policy.workspace_backends
        )

    def _uses_workspace_e2b(self, saved: dict) -> bool:
        return bool(
            self.allows_workspace_e2b
            and saved.get('backend') == 'e2b'
            and saved.get('e2b')
            and saved.get('e2b_source') != 'platform'
        )

    @staticmethod
    def _reject_disallowed_cloud_e2b_endpoint(url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != 'https':
            raise BoxValidationError('Cloud E2B endpoints require HTTPS')
        try:
            host = (parts.hostname or '').encode('idna').decode('ascii').lower().rstrip('.')
        except UnicodeError:
            raise BoxValidationError('Invalid E2B endpoint hostname') from None
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            labels = host.split('.')
            # A numeric final label may be interpreted as a non-canonical IP address.
            public = (
                len(labels) > 1
                and not host.endswith(('.localhost', '.local', '.internal', '.svc'))
                and not re.fullmatch(r'(?:0x[0-9a-f]+|[0-9]+)', labels[-1])
                and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)
            )
        else:
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            public = addr.is_global and not addr.is_multicast and not addr.is_reserved
        if not public:
            raise BoxValidationError('E2B endpoints cannot target local, private, or cluster-internal addresses')

    async def _prepare_e2b_config(self, context: TenantContext, draft: dict) -> E2BConnectionConfig:
        from .settings import get_settings

        if 'backend' not in BoxSpec.model_fields:
            raise BoxValidationError('Workspace sandbox settings require an upgraded Box SDK and Runtime')
        if self._cloud_managed and not self.allows_workspace_e2b:
            raise BoxValidationError('Custom E2B configuration is restricted by platform policy')
        if not isinstance(draft, dict) or set(draft) - {'api_url', 'sandbox_url', 'api_key', 'template'}:
            raise BoxValidationError('Invalid E2B connection configuration')
        entry = (await get_settings(self.ap, context.workspace_uuid))['e2b']
        from langbot_plugin.box.models import DEFAULT_E2B_API_URL, DEFAULT_E2B_SANDBOX_URL

        if entry:
            current = entry['config']
            config = {**current, **draft}
        else:
            if self._cloud_managed:
                # Never inherit platform-managed deployment credentials into a tenant workspace draft.
                current = {
                    'api_url': DEFAULT_E2B_API_URL,
                    'sandbox_url': DEFAULT_E2B_SANDBOX_URL,
                    'api_key': '',
                    'template': 'base',
                }
            else:
                dep = self._deployment_e2b_config()
                current = {
                    'api_url': dep.get('api_url') or DEFAULT_E2B_API_URL,
                    'sandbox_url': dep.get('sandbox_url') or DEFAULT_E2B_SANDBOX_URL,
                    'api_key': dep.get('api_key', ''),
                    'template': dep.get('template') or 'base',
                }
            config = {**current}
            for key in ('api_url', 'sandbox_url', 'template'):
                if isinstance(draft.get(key), str) and draft[key].strip():
                    config[key] = draft[key].strip()
            if 'api_key' in draft:
                config['api_key'] = draft['api_key']
        if not draft.get('api_key'):
            if any(
                str(config.get(key, '')).strip().rstrip('/') != str(current.get(key, '')).strip().rstrip('/')
                for key in ('api_url', 'sandbox_url')
            ):
                raise BoxValidationError('A new API key is required when E2B addresses change')
            config['api_key'] = current.get('api_key', '')
        return self._validate_workspace_e2b(config)

    def _validate_workspace_e2b(self, config: dict) -> E2BConnectionConfig:
        from langbot_plugin.box.models import E2BConnectionConfig

        try:
            model = E2BConnectionConfig.model_validate(config)
        except (pydantic.ValidationError, ValueError):
            raise BoxValidationError('Provide valid E2B API URL, sandbox URL and API key') from None
        if self._cloud_managed:
            if not model.api_key.strip():
                raise BoxValidationError('Provide a valid E2B API key')
            self._reject_disallowed_cloud_e2b_endpoint(model.api_url)
            self._reject_disallowed_cloud_e2b_endpoint(model.sandbox_url)
            if not all(
                self._admission_policy.allows_workspace_endpoint(url) for url in (model.api_url, model.sandbox_url)
            ):
                raise BoxValidationError('This E2B endpoint requires operator approval')
        return model

    def configured_workspace_limit_defaults(self) -> dict:
        config = get_box_config(self.ap)
        from .settings import WorkspaceLimits

        try:
            return WorkspaceLimits.model_validate(config.get('workspace_limit_defaults') or {}).model_dump(
                exclude_none=True
            )
        except pydantic.ValidationError:
            raise BoxValidationError('Invalid deployment workspace limit defaults') from None

    def workspace_limit_caps(self) -> dict:
        config = get_box_config(self.ap)
        from .settings import WorkspaceLimits

        try:
            caps = WorkspaceLimits.model_validate(config.get('workspace_limit_caps') or {}).model_dump(
                exclude_none=True
            )
        except pydantic.ValidationError:
            raise BoxValidationError('Invalid deployment workspace limit caps') from None
        if self._cloud_managed and self._admission_policy is not None:
            ceiling = min(self._admission_policy.max_timeout_sec, self.profile.max_timeout_sec)
            if 'timeout_sec' in self.profile.locked:
                ceiling = min(ceiling, self.profile.timeout_sec)
            caps['timeout_sec'] = min(ceiling, caps.get('timeout_sec', ceiling))
        return caps

    def workspace_limit_defaults(self, *, session_ttl_sec: int | None = None) -> dict:
        caps = self.workspace_limit_caps()
        effective_ttl = session_ttl_sec if (isinstance(session_ttl_sec, int) and session_ttl_sec > 0) else 300
        if self._cloud_managed and self._admission_policy is not None:
            policy = self._admission_policy
            quota = policy.workspace_quota_mb if policy.workspace_quota_mb > 0 else None
            defaults = {
                'timeout_sec': policy.max_timeout_sec,
                'idle_ttl_sec': effective_ttl,
                'max_sessions': policy.max_sessions,
                'cpus': policy.cpus,
                'memory_mb': policy.memory_mb,
                'pids_limit': policy.pids_limit,
                'workspace_quota_mb': quota,
            }
        else:
            config = get_box_config(self.ap)
            raw_max_sessions = (config.get('limits') or {}).get('max_sessions', 64)
            base_max_sessions = (
                raw_max_sessions
                if isinstance(raw_max_sessions, int)
                and not isinstance(raw_max_sessions, bool)
                and raw_max_sessions >= 1
                else 64
            )
            raw_quota = (
                self.workspace_quota_mb if self.workspace_quota_mb is not None else self.profile.workspace_quota_mb
            )
            quota = raw_quota if (isinstance(raw_quota, int) and raw_quota > 0) else None
            defaults = {
                'timeout_sec': self.profile.timeout_sec,
                'idle_ttl_sec': effective_ttl,
                'max_sessions': base_max_sessions,
                'cpus': self.profile.cpus,
                'memory_mb': self.profile.memory_mb,
                'pids_limit': self.profile.pids_limit,
                'workspace_quota_mb': quota,
            }
            for key, value in self.configured_workspace_limit_defaults().items():
                if key not in self.profile.locked:
                    defaults[key] = value
        for key, cap_value in caps.items():
            current = defaults.get(key)
            defaults[key] = min(current, cap_value) if current is not None else cap_value
        return defaults

    def _limit_capabilities(self, item: dict) -> dict:
        capabilities = dict(item.get('limit_capabilities') or {})
        if self._cloud_managed:
            managed = dict.fromkeys(_WORKSPACE_LIMIT_KEYS, False)
            managed['timeout_sec'] = (
                self._admission_policy is not None
                and item.get('name')
                in (self._admission_policy.required_backend, *self._admission_policy.workspace_backends)
                and capabilities.get('timeout_sec') is True
                and 'timeout_sec' not in self.profile.locked
            )
            return managed
        for key in getattr(self.profile, 'locked', ()):
            capabilities[key] = False
        capabilities['workspace_quota_mb'] = (
            capabilities.get('workspace_quota_mb') is True and 'workspace_quota_mb' not in self.profile.locked
        )
        return capabilities

    def _prepare_limits(self, limits: dict, backend: str, settings: dict) -> dict:
        from .settings import WorkspaceLimits

        try:
            values = WorkspaceLimits.model_validate(limits).model_dump(exclude_none=True)
        except pydantic.ValidationError:
            raise BoxValidationError('Invalid workspace sandbox limits') from None
        item = next((item for item in settings['backends'] if item['name'] == backend), {})
        capabilities = item.get('limit_capabilities') or {}
        caps = self.workspace_limit_caps()
        for key, value in values.items():
            if not capabilities.get(key):
                raise BoxValidationError(f'{key} is not supported by this backend or deployment policy')
            if key in caps and value > caps[key]:
                raise BoxValidationError(f'{key} exceeds the deployment limit')
        return values

    async def _sync_runtime_max_sessions(self, desired_max_sessions: int | None) -> None:
        if self._cloud_managed or not desired_max_sessions:
            return
        epoch = self._connection_epoch
        async with self._sync_max_sessions_lock:
            reconnecting = asyncio.current_task() is self._reconnect_task
            if epoch != self._connection_epoch or (not self._available and not reconnecting):
                return
            init_fn = getattr(self.client, 'init', None)
            if not callable(init_fn):
                return
            base_limits = dict(get_box_config(self.ap).get('limits') or {})
            raw_base_max = base_limits.get('max_sessions', 64)
            base_max = (
                raw_base_max
                if isinstance(raw_base_max, int) and not isinstance(raw_base_max, bool) and raw_base_max >= 1
                else 64
            )
            effective_max = max(base_max, desired_max_sessions)
            if self._runtime_max_sessions is not None and effective_max <= self._runtime_max_sessions:
                return
            if self._runtime_max_sessions is None and effective_max <= base_max:
                return
            updated_limits = {**base_limits, 'max_sessions': effective_max}
            await init_fn({'limits': updated_limits})
            if epoch != self._connection_epoch:
                return
            self._runtime_max_sessions = effective_max
            if self._runtime_connector is not None:
                self._runtime_connector.update_max_sessions(effective_max)

    @staticmethod
    def _apply_workspace_limits(payload: dict, entry: dict) -> dict:
        payload = dict(payload)
        values = entry.get('config', {})
        for key, value in values.items():
            if key == 'timeout_sec':
                try:
                    requested = _INT_ADAPTER.validate_python(payload.get(key, value))
                except pydantic.ValidationError:
                    raise BoxValidationError('timeout_sec must be an integer') from None
                payload[key] = min(requested, value)
            else:
                payload['workspace_max_sessions' if key == 'max_sessions' else key] = value
        return payload

    def _record_managed_process_capabilities(self, items: list[dict]) -> None:
        for item in items:
            if (
                isinstance(item, dict)
                and isinstance(item.get('name'), str)
                and isinstance(item.get('managed_processes'), bool)
            ):
                self._managed_process_capabilities[item['name']] = item['managed_processes']

    async def backend_supports_managed_processes(self, backend: str) -> bool:
        cached = self._managed_process_capabilities.get(backend)
        if cached is not None:
            return cached
        async with self._managed_process_capabilities_lock:
            cached = self._managed_process_capabilities.get(backend)
            if cached is not None:
                return cached
            items = await self.client.get_backends()
            self._record_managed_process_capabilities(items)
            return any(item['name'] == backend and item.get('managed_processes', False) for item in items)

    def _check_backend_profile(self, item: dict) -> dict:
        return self._backend_policy.check_profile(item, self.profile)

    async def get_workspace_backend_settings(
        self,
        context: TenantContext,
        *,
        refresh: bool = False,
        e2b_draft: dict | None = None,
        e2b_model: E2BConnectionConfig | None = None,
        e2b_source: Literal['platform', 'workspace'] | None = None,
        validate_e2b_template: bool = False,
    ) -> dict:
        from .settings import get_settings

        await self._validated_execution_context(context)
        if 'backend' not in BoxSpec.model_fields:
            raise BoxValidationError('Workspace sandbox settings require an upgraded Box SDK and Runtime')
        saved = await get_settings(self.ap, context.workspace_uuid)
        entry = saved['e2b'] if not self._cloud_managed or self.allows_workspace_e2b else None
        if e2b_source == 'platform':
            raise BoxValidationError('Platform E2B is no longer available; select OpenSandbox')
        model = (
            e2b_model
            if e2b_model is not None
            else await self._prepare_e2b_config(context, e2b_draft)
            if e2b_draft is not None
            else self._validate_workspace_e2b(entry['config'])
            if entry
            else None
        )
        if model is not None:
            private = model.model_dump()
        elif self._cloud_managed:
            private = {}
        else:
            private = self._deployment_e2b_config()
        public = {key: private.get(key, '') for key in ('api_url', 'sandbox_url', 'template')}
        public.update(
            api_key_configured=bool(private.get('api_key')),
            source='workspace' if (entry or model is not None) else 'deployment',
        )
        backends = []
        if self._available:
            options = {'refresh': refresh, 'validate_e2b_template': validate_e2b_template}
            if getattr(self.client, 'supports_workspace_probes', False) is True:
                options['workspace_uuid'] = context.workspace_uuid
            if model is not None:
                options['e2b_config'] = model
            backends = await self.client.get_backends(**options)
            self._record_managed_process_capabilities(backends)
            backends = [
                dict(self._check_backend_profile(item), limit_capabilities=self._limit_capabilities(item))
                for item in backends
            ]
            if self._cloud_managed:
                backends = [
                    dict(item, available=False, reason='policy_restricted')
                    if item['name']
                    not in (self._admission_policy.required_backend, *self._admission_policy.workspace_backends)
                    else item
                    for item in backends
                ]
        effective = saved['backend'] or (
            (await self.client.get_backend_info()).get('name') if self._available else None
        )
        session_ttl_sec: int | None = None
        if self._available:
            try:
                runtime_status = await self.client.get_status(action_context=self._action_context(context))
                raw_ttl = runtime_status.get('session_ttl_sec') if isinstance(runtime_status, dict) else None
                if isinstance(raw_ttl, int) and not isinstance(raw_ttl, bool) and raw_ttl > 0:
                    session_ttl_sec = raw_ttl
            except Exception:
                pass
        result = {
            'backend': saved['backend'],
            'effective_backend': effective,
            'platform_sandbox': None,
            'backends': backends,
            'enabled': self._enabled,
            'e2b': public,
            'e2b_configurable': not self._cloud_managed or self.allows_workspace_e2b,
            'limits': (saved.get('limits') or {}).get('config', {}),
            'limit_defaults': self.workspace_limit_defaults(session_ttl_sec=session_ttl_sec),
            'limit_caps': self.workspace_limit_caps(),
        }
        if self._cloud_managed and self._admission_policy is not None:
            required = self._admission_policy.required_backend
            result['effective_backend'] = 'e2b' if self._uses_workspace_e2b(saved) else required
            platform_cfg = self._billing.snapshot()
            if platform_cfg is not None and platform_cfg.backend == required == 'opensandbox':
                summary = platform_cfg.public_summary()
                if self._requires_platform_choice(required, saved):
                    summary['requires_confirmation'] = True
                result['platform_sandbox'] = summary
        return result

    async def test_workspace_backend(self, context: TenantContext, backend: str) -> dict:
        """Check the selected image via the authenticated, quota-bound execution path."""
        if self._cloud_managed:
            raise BoxValidationError('This deployment does not allow workspace execution probes')
        settings = await self.get_workspace_backend_settings(context, refresh=True)
        item = next((row for row in settings['backends'] if row['name'] == backend), None)
        if not item or not item['available'] or not (item.get('capabilities') or {}).get('execution_probe'):
            raise BoxValidationError('The selected sandbox backend is unavailable')
        marker = uuid.uuid4().hex
        start = time.monotonic()
        try:
            result = await self.execute_in_context(
                context,
                {'cmd': 'printf ' + marker, 'timeout_sec': 8},
                selected_backend=backend,
                ephemeral=True,
                require_cleanup=True,
            )
            ok = result.ok and result.stdout == marker and result.backend_name == backend
        except BoxError:
            ok = False
        item['probe'] = {'ok': ok, 'duration_ms': int((time.monotonic() - start) * 1000)}
        if not ok:
            item.update(available=False, reason='probe_failed')
        return settings

    async def set_workspace_backend(
        self,
        context: TenantContext,
        backend: str,
        *,
        e2b_draft: dict | None = None,
        e2b_source: Literal['platform', 'workspace'] | None = None,
        limits: dict | None = None,
    ) -> dict:
        from .settings import SELECTABLE_BACKENDS, get_settings, set_backend

        if backend not in SELECTABLE_BACKENDS:
            raise BoxValidationError('Unsupported sandbox backend')
        provider = PLATFORM_BACKENDS.get(backend)
        if self._cloud_managed and provider and provider.platform_only:
            if e2b_source is not None or e2b_draft is not None:
                raise BoxValidationError('Platform sandbox does not accept workspace credentials')
            if not self._billing.ready or self._billing.offer(backend) is None:
                raise BoxValidationError('Platform sandbox is not available')
        model = None
        e2b_to_save: dict | None = None
        persisted_source: Literal['platform', 'workspace'] | None = e2b_source
        check_source: Literal['platform', 'workspace'] | None = e2b_source
        if backend == 'e2b':
            if e2b_source == 'platform':
                raise BoxValidationError('Platform E2B is no longer available; select OpenSandbox')
            elif e2b_draft is not None:
                model = await self._prepare_e2b_config(context, e2b_draft)
                e2b_to_save = model.model_dump()
                check_source = 'workspace'
                persisted_source = 'workspace'
            elif e2b_source == 'workspace' or self._cloud_managed:
                saved = await get_settings(self.ap, context.workspace_uuid)
                entry = saved.get('e2b')
                if not entry:
                    raise BoxValidationError('E2B credentials are required')
                model = self._validate_workspace_e2b(entry['config'])
                check_source = 'workspace'
                persisted_source = 'workspace'
        elif e2b_draft is not None:
            model = await self._prepare_e2b_config(context, e2b_draft)
            e2b_to_save = model.model_dump()
        settings = await self.get_workspace_backend_settings(
            context, refresh=True, e2b_model=model, e2b_source=check_source
        )
        if not any(item['name'] == backend and item['available'] for item in settings['backends']):
            raise BoxValidationError('The selected sandbox backend is unavailable')
        values = limits if limits is not None else settings.get('limits', {})
        checked_limits = self._prepare_limits(values, backend, settings)
        await set_backend(
            self.ap,
            context.workspace_uuid,
            backend,
            e2b_config=e2b_to_save,
            e2b_source=persisted_source,
            limits=checked_limits if limits is not None else None,
        )
        await self._sync_runtime_max_sessions(checked_limits.get('max_sessions'))
        return await self.get_workspace_backend_settings(context)

    async def reset_workspace_backend(self, context: TenantContext) -> dict:
        from .settings import reset_settings

        await self._validated_execution_context(context)
        await reset_settings(self.ap, context.workspace_uuid)
        return {'reset': True}

    def _workspace_backend_payload(self, payload: dict, selection: WorkspaceSandboxSelection) -> dict:
        payload = self._apply_workspace_limits(payload, selection.limits)
        payload.pop('e2b_config', None)
        backend = selection.backend
        if backend is not None:
            payload['backend'] = backend
        if selection.credential_source == 'platform':
            self._billing.bind(payload, selection.platform_config)
        elif backend == 'e2b':
            config = selection.e2b_config
            if config is not None:
                payload['e2b_config'] = dict(config)
            payload['image'] = (config or self._deployment_e2b_config()).get('template') or 'base'
            payload['credential_source'] = 'workspace' if selection.credential_source == 'workspace' else 'local'
        if self._cloud_managed:
            return payload

        if selection.limits.get('config'):
            marker = '-limits-' + selection.limits['revision']
            if marker not in payload['session_id']:
                payload['session_id'] += marker
        if backend is not None:
            suffix = '-backend-' + backend
            if selection.settings_revision:
                suffix += '-' + selection.settings_revision
            if not payload['session_id'].endswith(suffix):
                payload['session_id'] += suffix
        return payload

    async def create_session(
        self,
        context: TenantContext,
        spec_payload: dict,
        *,
        selected_backend: str | None = None,
        selected_e2b_config: dict | None = None,
        selected_limits: dict | None = None,
        query=None,
    ) -> dict:
        execution_context = await self._validated_execution_context(context)
        artifact_mounts = await self.prepare_execution_artifacts(query, execution_context)
        selected = await self._execution_selection(
            execution_context, selected_backend, selected_e2b_config, selected_limits
        )
        spec_payload = self._managed_policy_payload(
            execution_context,
            spec_payload,
            trusted_artifact_mounts=artifact_mounts,
            workspace_credentials=selected.credential_source == 'workspace',
            managed_assistant=getattr(query, '_managed_assistant', False) is True,
        )
        grant = await self._require_validated_workspace_sandbox(execution_context, selected, may_create=True)
        if (
            getattr(query, '_sandbox_scope', None) is not None
            and self._cloud_managed
            and not (grant and grant.custom_scope)
        ):
            raise BoxValidationError('Isolated sandbox scopes are unavailable on this plan')
        spec_payload = self._workspace_backend_payload(spec_payload, selected)
        workspace_timeout = (selected.limits.get('config') or {}).get('timeout_sec')
        spec = self.build_spec(spec_payload, max_timeout_sec=workspace_timeout)
        await self._sync_runtime_max_sessions(spec.workspace_max_sessions)
        try:
            return await self.client.create_session(spec, action_context=self._action_context(execution_context))
        except (BoxQueueFullError, BoxQueueTimeoutError) as exc:
            from ..i18n import t

            raise type(exc)(t('Sandbox is busy; try again later.')) from exc

    async def start_managed_process(
        self,
        context: TenantContext,
        session_id: str,
        process_payload: dict,
    ) -> BoxManagedProcessInfo:
        self._reject_cloud_managed_process()
        execution_context = await self._validated_execution_context(context)
        process_spec = BoxManagedProcessSpec.model_validate(process_payload)
        return await self.client.start_managed_process(
            session_id,
            process_spec,
            action_context=self._action_context(execution_context),
        )

    async def get_managed_process(
        self,
        context: TenantContext,
        session_id: str,
        process_id: str = 'default',
    ) -> BoxManagedProcessInfo:
        self._reject_cloud_managed_process()
        execution_context = await self._validated_execution_context(context)
        return await self.client.get_managed_process(
            session_id,
            process_id,
            action_context=self._action_context(execution_context),
        )

    async def stop_managed_process(
        self,
        context: TenantContext,
        session_id: str,
        process_id: str = 'default',
    ) -> None:
        self._reject_cloud_managed_process()
        execution_context = await self._validated_execution_context(context)
        return await self.client.stop_managed_process(
            session_id,
            process_id,
            action_context=self._action_context(execution_context),
        )

    def _get_managed_process_websocket_url(
        self,
        context: TenantContext,
        session_id: str,
        process_id: str = 'default',
    ) -> str:
        getter = getattr(self.client, 'get_managed_process_websocket_url', None)
        if getter is None:
            raise BoxValidationError('box runtime client does not support managed process websocket attach')
        ws_relay_base_url = (
            self._runtime_connector.ws_relay_base_url
            if self._runtime_connector is not None
            else 'http://127.0.0.1:5410'
        )
        return getter(
            session_id,
            ws_relay_base_url,
            process_id,
            action_context=self._action_context(context),
        )

    async def get_managed_process_websocket_connection(
        self,
        context: TenantContext,
        session_id: str,
        process_id: str = 'default',
    ) -> tuple[str, dict[str, str]]:
        """Resolve a relay URL and headers after fencing the placement.

        The shared Box control secret is transported only in headers.  The
        Workspace and generation headers bind the relay to the same trusted
        execution context used by the action RPC that created the process.
        """

        self._reject_cloud_managed_process()
        execution_context = await self._validated_execution_context(context)
        if self._runtime_connector is None:
            raise BoxValidationError(
                'box runtime connector does not support authenticated managed process websocket attach'
            )
        action_context = self._action_context(execution_context)
        return (
            self._get_managed_process_websocket_url(
                execution_context,
                session_id,
                process_id,
            ),
            self._runtime_connector.get_relay_headers(action_context),
        )

    def _serialize_result(self, result: BoxExecutionResult) -> dict:
        stdout, stdout_truncated = self._truncate(result.stdout)
        stderr, stderr_truncated = self._truncate(result.stderr)

        return {
            'session_id': result.session_id,
            'backend': result.backend_name,
            'status': result.status.value,
            'ok': result.ok,
            'exit_code': result.exit_code,
            'stdout': stdout,
            'stderr': stderr,
            'stdout_truncated': stdout_truncated,
            'stderr_truncated': stderr_truncated,
            'duration_ms': result.duration_ms,
        }

    def _truncate(self, text: str) -> tuple[str, bool]:
        if len(text) <= self.output_limit_chars:
            return text, False
        if self.output_limit_chars <= 0:
            return '', True

        head_size = 0
        tail_size = 0
        notice = ''
        # Recompute once the omitted count is known so the final payload
        # stays within output_limit_chars even after adding the notice.
        for _ in range(4):
            omitted = max(len(text) - head_size - tail_size, 0)
            notice = f'\n\n... [{omitted} characters truncated] ...\n\n'
            available = self.output_limit_chars - len(notice)
            if available <= 0:
                return notice[: self.output_limit_chars], True

            new_head_size = int(available * 0.6)
            new_tail_size = available - new_head_size
            if new_head_size == head_size and new_tail_size == tail_size:
                break
            head_size = new_head_size
            tail_size = new_tail_size

        head = text[:head_size]
        tail = text[-tail_size:] if tail_size else ''
        truncated = f'{head}{notice}{tail}'
        return truncated[: self.output_limit_chars], True

    def _summarize_spec(self, spec: BoxSpec) -> dict:
        return {
            'session_id': spec.session_id,
            'workdir': spec.workdir,
            'mount_path': spec.mount_path,
            'timeout_sec': spec.timeout_sec,
            'network': spec.network.value,
            'image': spec.image,
            'host_path': spec.host_path,
            'host_path_mode': spec.host_path_mode.value,
            'cpus': spec.cpus,
            'memory_mb': spec.memory_mb,
            'pids_limit': spec.pids_limit,
            'read_only_rootfs': spec.read_only_rootfs,
            'workspace_quota_mb': spec.workspace_quota_mb,
            'env_count': len(spec.env),
        }

    def _summarize_result(self, result: BoxExecutionResult) -> dict:
        return {
            'session_id': result.session_id,
            'backend': result.backend_name,
            'status': result.status.value,
            'exit_code': result.exit_code,
            'duration_ms': result.duration_ms,
            'stdout_chars': len(result.stdout),
            'stderr_chars': len(result.stderr),
        }

    def _local_config(self) -> dict:
        """Return ``box.local`` from instance config.

        Environment overrides are applied uniformly by
        ``LoadConfigStage._apply_env_overrides_to_config`` before this is read,
        so no box-specific env parsing happens here.
        """
        return dict(get_raw_box_config(self.ap).get('local') or {})

    def _load_enabled(self) -> bool:
        """Read ``box.enabled`` (top-level, not ``box.local.*``). Default True
        — disabling is opt-in. Accepts bool, ``'true'``/``'false'`` strings,
        and the standard env-overridden truthy values that
        ``LoadConfigStage._apply_env_overrides_to_config`` produces."""
        raw = get_box_config(self.ap).get('enabled', True)
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() not in ('false', '0', 'no', 'off', '')

    def _load_custom_image(self) -> str | None:
        raw = str(self._local_config().get('image', '') or '').strip()
        return raw or None

    def _load_workspace_quota_mb(self) -> int | None:
        raw_value = self._local_config().get('workspace_quota_mb')
        if raw_value in (None, ''):
            return None
        try:
            value = _INT_ADAPTER.validate_python(raw_value)
        except pydantic.ValidationError as exc:
            raise BoxValidationError('workspace_quota_mb must be an integer greater than or equal to 0') from exc
        if value < 0:
            raise BoxValidationError('workspace_quota_mb must be greater than or equal to 0')
        return value

    def _load_default_env(self) -> dict[str, str]:
        """Return ``box.local.env`` as operator-provided sandbox defaults.

        These values are merged into every Box exec payload so sandbox commands
        can read settings such as a service base URL. A per-call ``env`` supplied
        by the agent or caller overrides the matching defaults. Non-dict configs
        and non-string keys or values are ignored.

        The setting is instance-wide, so it is disabled in multi-workspace
        deployments to keep operator values from reaching every tenant's sandbox.
        """
        raw_env = self._local_config().get('env')
        if not isinstance(raw_env, dict):
            return {}
        if self._cloud_managed:
            if raw_env:
                self.ap.logger.warning('box.local.env is ignored in multi-workspace deployments.')
            return {}

        env: dict[str, str] = {}
        for key, value in raw_env.items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            normalized_key = key.strip()
            if not normalized_key:
                continue
            env[normalized_key] = value
        return env

    def _load_profile(self) -> BoxProfile:
        profile_name = str(self._local_config().get('profile', 'default')).strip() or 'default'

        profile = BUILTIN_PROFILES.get(profile_name)
        if profile is None:
            available = ', '.join(sorted(BUILTIN_PROFILES))
            raise BoxValidationError(f"unknown box profile '{profile_name}', available profiles: {available}")
        return profile

    def _apply_profile(self, params: dict, *, max_timeout_sec: int | None = None):
        """Merge profile defaults into *params* in-place, enforce locked fields and clamp timeout."""
        profile = self.profile
        _PROFILE_FIELDS = (
            'image',
            'network',
            'timeout_sec',
            'host_path_mode',
            'cpus',
            'memory_mb',
            'pids_limit',
            'read_only_rootfs',
            'workspace_quota_mb',
        )

        for field in _PROFILE_FIELDS:
            profile_value = getattr(profile, field)
            raw_value = profile_value.value if isinstance(profile_value, enum.Enum) else profile_value

            if field in profile.locked:
                params[field] = raw_value
            elif field not in params:
                params[field] = raw_value

        timeout = params.get('timeout_sec')
        try:
            normalized_timeout = _INT_ADAPTER.validate_python(timeout)
        except pydantic.ValidationError:
            return

        timeout_ceiling = (
            profile.max_timeout_sec
            if 'timeout_sec' in profile.locked or max_timeout_sec is None
            else max(profile.max_timeout_sec, max_timeout_sec)
        )
        if normalized_timeout > timeout_ceiling:
            params['timeout_sec'] = timeout_ceiling

    # ── Observability ─────────────────────────────────────────────────

    def _record_error(self, exc: Exception, query: pipeline_query.Query):
        telemetry_features.increment(self.ap, 'sandbox', 'errors', query=query)
        self._recent_errors.append(
            {
                'timestamp': _dt.datetime.now(_UTC).isoformat(),
                'type': type(exc).__name__,
                'message': str(exc),
                'query_id': str(query.query_id),
                'instance_uuid': str(getattr(query, 'instance_uuid', '') or ''),
                'workspace_uuid': str(getattr(query, 'workspace_uuid', '') or ''),
            }
        )

    def get_recent_errors(self, context: TenantContext) -> list[dict]:
        execution_context = self._execution_context(context)
        return [
            error
            for error in self._recent_errors
            if error.get('instance_uuid') == execution_context.instance_uuid
            and error.get('workspace_uuid') == execution_context.workspace_uuid
        ]

    def _sync_runtime_backend_info(self, backend_info: object) -> None:
        if isinstance(backend_info, dict) and backend_info.get('available') is True and backend_info.get('name'):
            self._runtime_backend_info = dict(backend_info)
        elif isinstance(backend_info, dict) and backend_info.get('available') is False:
            self._runtime_backend_info = None

    def _can_reuse_runtime_backend_status(self, selected: str, backend_info: object) -> bool:
        if not isinstance(backend_info, dict):
            return False
        if backend_info.get('name') != selected or not isinstance(backend_info.get('available'), bool):
            return False
        if self._cloud_managed:
            return self._admission_policy is not None and selected == self._admission_policy.required_backend
        return self._backend_policy.can_reuse_default_probe(selected, backend_info)

    def runtime_readiness_url(self) -> str | None:
        """HTTP readiness URL of an external Box Runtime, or None for stdio."""

        connector = self._runtime_connector
        if connector is None or not self._enabled or not connector.uses_websocket():
            return None
        return f'{connector.ws_relay_base_url.rstrip("/")}/readyz'

    def runtime_ops_summary(self) -> dict:
        """Instance-level Core view of Box for the Cloud ops channel, without tenant data."""

        error_types = collections.Counter(str(error.get('type') or 'unknown') for error in self._recent_errors)
        backend_info = self._runtime_backend_info or {}
        return {
            'enabled': self._enabled,
            'available': self._available,
            'reconnecting': self._reconnecting,
            'connector_error': self._connector_error[:200] if self._connector_error else None,
            'managed_admission_required': self._cloud_managed,
            'admission_required_backend': (
                self._admission_policy.required_backend if self._admission_policy is not None else None
            ),
            'profile': getattr(self.profile, 'name', None),
            'runtime_backend': backend_info.get('name'),
            'runtime_max_sessions': self._runtime_max_sessions,
            'metering_ready': self._billing.ready,
            'usage_reporting': dict(self._usage_stats),
            'recent_errors': {
                'buffered': len(self._recent_errors),
                'by_type': dict(error_types),
            },
        }

    async def get_backend_status(self) -> dict:
        """Return instance-level backend readiness without tenant resource data."""

        if not self._available:
            return {'available': False, 'enabled': self._enabled, 'connector_error': self._connector_error}
        epoch = self._connection_epoch
        backend = await self.client.get_backend_info()
        async with self._runtime_backend_info_lock:
            if epoch != self._connection_epoch:
                return {'available': False, 'enabled': self._enabled, 'connector_error': self._connector_error}
            self._sync_runtime_backend_info(backend)
        return {'available': bool(backend.get('available', False)), 'enabled': self._enabled, 'backend': backend}

    async def get_status(self, context: TenantContext) -> dict:
        timing_started = time.perf_counter()
        execution_context = await self._validated_execution_context(context)
        placement_ms = (time.perf_counter() - timing_started) * 1000
        action_context = self._action_context(execution_context)
        recent_error_count = len(self.get_recent_errors(execution_context))
        if not self._available:
            return {
                'available': False,
                'enabled': self._enabled,
                'profile': self.profile.name,
                'recent_error_count': recent_error_count,
                'connector_error': self._connector_error,
            }
        from .settings import get_settings

        settings_started = time.perf_counter()
        saved = await get_settings(self.ap, execution_context.workspace_uuid)
        settings_uow_ms = (time.perf_counter() - settings_started) * 1000
        if self._cloud_managed:
            selection = self._saved_selection(self._admission_policy.required_backend, saved)
            await self._require_validated_workspace_sandbox(execution_context, selection)
        runtime_rpc_started = time.perf_counter()
        epoch = self._connection_epoch
        try:
            runtime_status = await self.client.get_status(action_context=action_context)
        except Exception as exc:
            # RPC failed — the runtime likely just disconnected and the
            # heartbeat hasn't flipped _available yet.
            return {
                'available': False,
                'enabled': self._enabled,
                'profile': self.profile.name,
                'recent_error_count': recent_error_count,
                'connector_error': str(exc),
            }
        runtime_rpc_ms = (time.perf_counter() - runtime_rpc_started) * 1000
        # Backend state can be unavailable even when the connector is healthy
        # (operator selected nsjail but the binary is missing, Docker daemon
        # went down after the runtime started, E2B credentials wrong, ...).
        # Report the combined state in the top-level ``available`` so the
        # frontend banner / ``useBoxStatus`` hook / native-tool gate all
        # agree on "actually usable" rather than "connector alive". The
        # detailed ``backend`` object stays in the payload so the dialog
        # can still show which backend was tried.
        backend_info = runtime_status.get('backend') if isinstance(runtime_status, dict) else None
        async with self._runtime_backend_info_lock:
            if epoch != self._connection_epoch:
                return {
                    'available': False,
                    'enabled': self._enabled,
                    'profile': self.profile.name,
                    'recent_error_count': recent_error_count,
                    'connector_error': self._connector_error,
                }
            self._sync_runtime_backend_info(backend_info)
        selected = saved.get('backend')
        if selected is None and isinstance(backend_info, dict) and backend_info.get('workspace_scoped'):
            selected = backend_info.get('name')
        probe_mode = 'default_only'
        probe_ms = 0.0
        post_placement_ms = 0.0
        if selected is not None:
            if self._can_reuse_runtime_backend_status(selected, backend_info):
                probe_mode = 'matched_runtime'
                post_started = time.perf_counter()
                await self._validated_execution_context(context)
                post_placement_ms = (time.perf_counter() - post_started) * 1000
            elif (
                self._cloud_managed
                and self._admission_policy is not None
                and selected != self._admission_policy.required_backend
                and not self._uses_workspace_e2b(saved)
            ):
                probe_mode = 'cloud_policy_restricted'
                post_started = time.perf_counter()
                await self._validated_execution_context(context)
                post_placement_ms = (time.perf_counter() - post_started) * 1000
                backend_info = {'name': selected, 'available': False, 'reason': 'policy_restricted'}
                runtime_status = {**runtime_status, 'backend': backend_info}
            else:
                probe_mode = 'full_enumeration'
                probe_started = time.perf_counter()
                candidates = (await self.get_workspace_backend_settings(context))['backends']
                probe_ms = (time.perf_counter() - probe_started) * 1000
                backend_info = next(
                    (item for item in candidates if item['name'] == selected), {'name': selected, 'available': False}
                )
                runtime_status = {**runtime_status, 'backend': backend_info}
        values = (saved.get('limits') or {}).get('config', {})
        capacity = runtime_status.get('capacity') or {}
        configured_defaults = self.configured_workspace_limit_defaults()
        configured_caps = self.workspace_limit_caps()
        workspace_cap = values.get('max_sessions') or configured_defaults.get('max_sessions')
        if 'max_sessions' in configured_caps:
            workspace_cap = (
                min(workspace_cap, configured_caps['max_sessions'])
                if workspace_cap
                else configured_caps['max_sessions']
            )
        if workspace_cap and capacity:
            if not self._cloud_managed and workspace_cap > capacity.get('limit', 0):
                await self._sync_runtime_max_sessions(workspace_cap)
                capacity = {**capacity, 'limit': workspace_cap}
            limit = min(workspace_cap, capacity.get('limit', workspace_cap))
            runtime_status = {
                **runtime_status,
                'capacity': {**capacity, 'limit': limit, 'remaining': max(0, limit - capacity.get('used', 0))},
            }
        if backend_info:
            backend_info = self._check_backend_profile(backend_info)
            runtime_status = {**runtime_status, 'backend': backend_info}
        backend_ok = bool(backend_info and backend_info.get('available', False))
        payload = {
            **runtime_status,
            'available': backend_ok,
            'enabled': self._enabled,
            'profile': self.profile.name,
            'recent_error_count': recent_error_count,
        }
        if not backend_ok and 'connector_error' not in payload:
            backend_name = backend_info.get('name') if backend_info else None
            if backend_name:
                payload['connector_error'] = f'Configured sandbox backend "{backend_name}" is unavailable'
            else:
                payload['connector_error'] = (
                    'No supported sandbox backend (Docker / nsjail / E2B / OpenSandbox) is available. '
                    'Trusted local development may explicitly select the unsafe host backend.'
                )
        self.ap.logger.info(
            'box_status_timing '
            f'workspace_uuid={execution_context.workspace_uuid} '
            f'mode=network selected_backend={selected or "default"} '
            f'probe_mode={probe_mode} '
            f'placement_ms={placement_ms:.3f} runtime_rpc_ms={runtime_rpc_ms:.3f} '
            f'settings_uow_ms={settings_uow_ms:.3f} probe_ms={probe_ms:.3f} '
            f'post_placement_ms={post_placement_ms:.3f} '
            f'total_ms={(time.perf_counter() - timing_started) * 1000:.3f}'
        )
        return payload
