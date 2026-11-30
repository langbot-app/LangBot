from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import datetime as _dt
import enum
import functools
import hashlib
import json
import mimetypes
import os
import posixpath
import re
import uuid
import secrets
import time
from typing import TYPE_CHECKING

import pydantic

from langbot_plugin.box.client import BoxRuntimeClient
from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.box.tenancy import box_namespace
from langbot_plugin.box.security import BOX_SHARED_WORKSPACE_PROBE_PREFIX
from .admission import SandboxAdmissionController, require_cloud_admission_policy
from .connector import BoxRuntimeConnector, _get_box_config
from . import secure_fs
from .export_errors import export_error, script_export_error, transport_export_error
from ..telemetry import features as telemetry_features
from ..api.http.context import ExecutionContext
from ..api.http.service.tenant import TenantContext, require_workspace_uuid
from langbot_plugin.box.errors import BoxAdmissionError, BoxError, BoxValidationError
from langbot_plugin.box.models import (
    BUILTIN_PROFILES,
    BoxExecutionResult,
    BoxHostMountMode,
    BoxManagedProcessInfo,
    BoxManagedProcessSpec,
    BoxMountSpec,
    BoxProfile,
    BoxSpec,
)

_INT_ADAPTER = pydantic.TypeAdapter(int)
_UTC = _dt.timezone.utc
_MAX_RECENT_ERRORS = 50
_MIB = 1024 * 1024
_DEFAULT_MAX_WORKSPACE_ENTRIES = 100_000
_HARD_MAX_WORKSPACE_ENTRIES = 1_000_000


def _create_shared_workspace_probe(root: str, marker_name: str, payload: bytes) -> None:
    """Create and durably flush a no-follow probe without blocking the event loop."""

    directory_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    nofollow = getattr(os, 'O_NOFOLLOW', 0)
    root_fd: int | None = None
    marker_fd: int | None = None
    marker_created = False
    try:
        root_fd = os.open(root, directory_flags | nofollow)
        marker_fd = os.open(
            marker_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
            0o600,
            dir_fd=root_fd,
        )
        marker_created = True
        remaining = memoryview(payload)
        while remaining:
            written = os.write(marker_fd, remaining)
            if written <= 0:
                raise BoxValidationError('Failed to write Cloud Box shared-volume probe')
            remaining = remaining[written:]
        os.fsync(marker_fd)
    except Exception:
        if root_fd is not None and marker_created:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(marker_name, dir_fd=root_fd)
        raise
    finally:
        if marker_fd is not None:
            os.close(marker_fd)
        if root_fd is not None:
            os.close(root_fd)


def _remove_shared_workspace_probe(root: str, marker_name: str) -> None:
    directory_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    nofollow = getattr(os, 'O_NOFOLLOW', 0)
    root_fd = os.open(root, directory_flags | nofollow)
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(marker_name, dir_fd=root_fd)
    finally:
        os.close(root_fd)


def _is_path_under(path: str, root: str) -> bool:
    """Check whether *path* equals *root* or is a child of *root*."""
    return path == root or path.startswith(f'{root}{os.sep}')


if TYPE_CHECKING:
    from langbot_plugin.box.models import E2BConnectionConfig

    from ..core import app as core_app
    import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query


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
        box_config = _get_box_config(ap)
        transfer_mode = box_config.get('file_transfer_mode', 'legacy')
        workspace_mode = box_config.get('workspace_mode', 'private')
        if transfer_mode not in ('legacy', 'network'):
            raise BoxValidationError('box.file_transfer_mode must be legacy or network')
        if workspace_mode not in ('private', 'shared'):
            raise BoxValidationError('box.workspace_mode must be private or shared')
        self.network_file_transfer = transfer_mode == 'network'
        self.file_transfer_mode = 'legacy' if workspace_mode == 'shared' else transfer_mode
        if self.file_transfer_mode == 'network':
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
        self.host_root = self._load_host_root()
        self.allowed_mount_roots = self._load_allowed_mount_roots()
        self.default_workspace = None if self.file_transfer_mode == 'network' else self._load_default_workspace()
        self.profile = self._load_profile()
        self.custom_image = self._load_custom_image()
        self.workspace_quota_mb = self._load_workspace_quota_mb()
        self.default_env = self._load_default_env()
        self._admission_policy = (
            require_cloud_admission_policy(_get_box_config(ap).get('admission')) if self._cloud_managed else None
        )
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
        self._closing = False
        self._available = False
        # Backend identity is stable for one connected Box Runtime. Avoid a
        # round-trip for every Runner Box acquisition and clear it on reconnect.
        self._runtime_backend_info: dict | None = None
        self._runtime_backend_info_lock = asyncio.Lock()
        self._managed_process_capabilities: dict[str, bool] = {}
        self._managed_process_capabilities_lock = asyncio.Lock()
        self._connector_error: str = ''
        self._reconnecting = False
        # Optional explicit override for shares_filesystem_with_box. None means
        # "derive from the connector transport". Set by tests / embedders that
        # know the real LangBot<->Box filesystem topology.
        self._shares_filesystem_with_box_override: bool | None = None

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
            self._ensure_default_workspace()
            await self._verify_cloud_runtime()
            self._available = True
            self._connector_error = ''
            self.ap.logger.info(
                f'LangBot Box runtime initialized: profile={self.profile.name} '
                f'default_workspace={self.default_workspace or "(none)"}'
            )
            # Cloud query directories use globally opaque query UUIDs. Never
            # sweep all tenants when a future replica joins the same logical
            # instance; that could delete another replica's in-flight files.
            if not self._cloud_managed and self.file_transfer_mode != 'network':
                await self._purge_attachment_dirs()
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
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return  # Another reconnect loop is already running
        self._reconnecting = True
        self._available = False
        self._runtime_backend_info = None
        self._managed_process_capabilities.clear()
        self._connector_error = 'Disconnected from Box runtime'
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
                await asyncio.sleep(delay)
                try:
                    await connector.reconnect()
                    self._ensure_default_workspace()
                    await self._verify_cloud_runtime()
                    if not self._cloud_managed and self.file_transfer_mode != 'network':
                        await self._purge_attachment_dirs()
                    self._available = True
                    self._runtime_backend_info = None
                    self._managed_process_capabilities.clear()
                    self._connector_error = ''
                    self.ap.logger.info('Box runtime reconnected, sandbox features restored.')
                    return
                except Exception as exc:
                    self._connector_error = str(exc)
                    self.ap.logger.warning(f'Box runtime reconnection failed: {exc}')
                    delay = min(delay * 2, max_delay)
        finally:
            self._reconnecting = False
            self._reconnect_task = None

    async def _verify_cloud_runtime(self) -> None:
        if not self._cloud_managed:
            return
        if self.file_transfer_mode != 'network':
            self._ensure_cloud_shared_workspace()
            await self._challenge_cloud_shared_workspace()
        backend_info = await self.client.get_backend_info()
        if (
            not isinstance(backend_info, dict)
            or backend_info.get('name') != 'nsjail'
            or backend_info.get('available') is not True
        ):
            raise BoxValidationError('Cloud Box nsjail isolation readiness failed')

    async def _challenge_cloud_shared_workspace(self) -> None:
        """Prove Core and Box Runtime see the same durable filesystem.

        Equal configured path strings are not evidence of a shared container
        volume. Core creates one high-entropy, no-follow marker under its
        canonical root and the authenticated Runtime host-control action reads
        that basename only. Any mismatch fails Cloud startup/reconnect closed.
        """

        if self.default_workspace is None:
            raise BoxValidationError('Cloud Box shared default_workspace is unavailable')

        marker_name = f'{BOX_SHARED_WORKSPACE_PROBE_PREFIX}{secrets.token_hex(16)}'
        marker_payload = secrets.token_bytes(64)
        expected_digest = hashlib.sha256(marker_payload).hexdigest()
        probe_created = False
        try:
            await asyncio.to_thread(
                _create_shared_workspace_probe,
                self.default_workspace,
                marker_name,
                marker_payload,
            )
            probe_created = True

            result = await self.client.verify_shared_workspace(marker_name)
            if (
                not isinstance(result, dict)
                or result.get('marker_name') != marker_name
                or result.get('size') != len(marker_payload)
                or not secrets.compare_digest(str(result.get('sha256') or ''), expected_digest)
            ):
                raise BoxValidationError(
                    'Cloud Box Core and Runtime do not share the configured durable Workspace volume'
                )
        except BoxValidationError:
            raise
        except Exception as exc:
            raise BoxValidationError('Cloud Box shared durable Workspace volume verification failed') from exc
        finally:
            if probe_created:
                await asyncio.to_thread(
                    _remove_shared_workspace_probe,
                    self.default_workspace,
                    marker_name,
                )

    @property
    def available(self) -> bool:
        return self._available

    @property
    def shares_filesystem_with_box(self) -> bool:
        """Whether LangBot and the Box runtime share a filesystem view.

        This is True only when Box runs as a local stdio child process of
        LangBot (same container/host). In that case host paths resolve
        identically on both sides and Core may perform local filesystem work.

        It is False for every separated deployment (Docker Compose, k8s
        sidecar, ``--standalone-box``, or an explicit ``runtime.endpoint``),
        where only explicitly shared and identically mounted roots can cross
        the process boundary.

        When Box is wired up with an injected client (tests, custom embeds)
        there is no connector to introspect; we conservatively report False.
        An explicit override can be set via ``_shares_filesystem_with_box`` (used by tests and any
        embedder that knows the real topology).
        """
        if self._shares_filesystem_with_box_override is not None:
            return self._shares_filesystem_with_box_override
        if self._runtime_connector is None:
            return False
        return not self._runtime_connector.uses_websocket()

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

    async def _require_validated_workspace_sandbox(self, execution_context: ExecutionContext) -> None:
        if not self._available:
            raise BoxError(
                'Box runtime is not available. Configure an available Box backend before using Box features.'
            )
        if self._cloud_managed:
            if self._admission is None:
                raise BoxAdmissionError('Cloud Box sandbox admission is unavailable')
            await self._admission.require(execution_context)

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
        if self.file_transfer_mode != 'network' or query is None:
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
        if self.file_transfer_mode != 'network':
            return
        from .runner import binding_for

        binding = binding_for(query, allow_closed=True)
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
        deadline = asyncio.get_running_loop().time() + 20
        while not task.done():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                task.cancel()
                task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
                raise BoxError('Timed out cleaning transient Box run files')
            try:
                await asyncio.wait_for(asyncio.shield(task), remaining)
            except asyncio.CancelledError:
                # Run finalization must finish even if cancellation is repeated.
                continue
            except asyncio.TimeoutError:
                continue
        if task.cancelled():
            raise BoxError('Box run file cleanup was cancelled')
        task.result()

    def _managed_policy_payload(
        self,
        context: TenantContext,
        spec_payload: dict,
        *,
        trusted_read_only_mounts: list[dict] | None = None,
        trusted_artifact_mounts: list[dict] | None = None,
    ) -> dict:
        """Reject tenant-owned policy fields and apply the Cloud hard policy."""

        payload = dict(spec_payload)
        if payload.get('local_mounts') and (self._cloud_managed or self.file_transfer_mode != 'network'):
            raise BoxAdmissionError('Local mounts require a self-hosted Docker network Box')
        if payload.get('artifact_mounts'):
            raise BoxAdmissionError('Runtime artifact mounts must be composed by the Host')
        if self.file_transfer_mode == 'network':
            if payload.get('host_path') or payload.get('extra_mounts') or trusted_read_only_mounts:
                raise BoxAdmissionError('Host filesystem mounts require legacy file transfer mode')
        if trusted_artifact_mounts:
            if self.file_transfer_mode != 'network':
                raise BoxAdmissionError('Runtime artifact references require network file transfer mode')
            from langbot_plugin.box.models import BoxArtifactMountSpec

            payload['artifact_mounts'] = [
                BoxArtifactMountSpec.model_validate(mount).model_dump(mode='json') for mount in trusted_artifact_mounts
            ]
        trusted_mounts = self._normalize_trusted_read_only_mounts(trusted_read_only_mounts or [])
        if not self._cloud_managed:
            if trusted_mounts:
                if payload.get('extra_mounts'):
                    raise BoxValidationError('extra_mounts and trusted_read_only_mounts cannot both be supplied')
                payload['extra_mounts'] = trusted_mounts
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
        }
        submitted_forged_fields = sorted(forged_fields.intersection(payload))
        if submitted_forged_fields:
            raise BoxAdmissionError(
                'Managed sandbox policy fields are host-controlled: ' + ', '.join(submitted_forged_fields)
            )

        submitted_session_id = str(payload.get('session_id', '') or '').strip()
        if submitted_session_id and submitted_session_id != policy.logical_session_id:
            raise BoxAdmissionError('Managed sandbox session_id is runtime-owned')
        submitted_network = str(getattr(payload.get('network'), 'value', payload.get('network', 'off')) or 'off')
        if submitted_network != 'off':
            raise BoxAdmissionError('Managed sandbox network access is disabled')
        if payload.get('extra_mounts'):
            raise BoxAdmissionError('Managed sandbox additional host mounts are disabled')
        submitted_mount_path = str(payload.get('mount_path', '/workspace') or '/workspace')
        if submitted_mount_path != '/workspace':
            raise BoxAdmissionError('Managed sandbox mount_path is runtime-owned')

        canonical_host_path = self._tenant_workspace(context)
        if canonical_host_path is None and self.file_transfer_mode != 'network':
            raise BoxAdmissionError('Managed sandbox Workspace path is unavailable')
        submitted_host_path = str(payload.get('host_path', '') or '').strip()
        if submitted_host_path and os.path.realpath(submitted_host_path) != os.path.realpath(canonical_host_path):
            raise BoxAdmissionError('Managed sandbox host_path is runtime-owned')

        timeout = payload.get('timeout_sec', policy.max_timeout_sec)
        if isinstance(timeout, bool) or not isinstance(timeout, int):
            raise BoxValidationError('timeout_sec must be an integer')
        payload.update(
            {
                'session_id': policy.logical_session_id,
                'network': 'off',
                'host_path': canonical_host_path,
                'mount_path': '/workspace',
                'extra_mounts': trusted_mounts,
                'persistent': True,
                'timeout_sec': min(timeout, policy.max_timeout_sec),
                'cpus': policy.cpus,
                'memory_mb': policy.memory_mb,
                'pids_limit': policy.pids_limit,
                'read_only_rootfs': policy.read_only_rootfs,
                'workspace_quota_mb': policy.workspace_quota_mb,
            }
        )
        return payload

    def _normalize_trusted_read_only_mounts(self, mounts: list[dict]) -> list[dict]:
        """Validate Core-composed artifacts before crossing into Box."""

        normalized: list[dict] = []
        for raw_mount in mounts:
            mount = BoxMountSpec.model_validate(raw_mount)
            if mount.mode != BoxHostMountMode.READ_ONLY:
                raise BoxAdmissionError('Core-composed additional mounts must be read-only')
            host_path = os.path.realpath(mount.host_path)
            if not os.path.isdir(host_path):
                raise BoxAdmissionError('Core-composed read-only mount source is unavailable')
            if not any(_is_path_under(host_path, root) for root in self.allowed_mount_roots):
                raise BoxAdmissionError('Core-composed read-only mount source is outside allowed_mount_roots')
            normalized.append(mount.model_copy(update={'host_path': host_path}).model_dump(mode='json'))
        return normalized

    def _reject_cloud_managed_process(self) -> None:
        if self._cloud_managed:
            raise BoxAdmissionError('Managed processes are disabled for Cloud sandboxes')

    def _tenant_workspace(self, context: TenantContext) -> str | None:
        if self.default_workspace is None:
            return None
        namespace = box_namespace(self._action_context(context))
        return os.path.join(self.default_workspace, 'tenants', namespace)

    def workspace_host_path(self, context: TenantContext) -> str | None:
        """Return the host path mounted as /workspace for one execution context."""

        return self._tenant_workspace(context)

    async def execute_spec_payload(
        self,
        spec_payload: dict,
        query: pipeline_query.Query,
        *,
        skip_host_mount_validation: bool = False,
        trusted_read_only_mounts: list[dict] | None = None,
    ) -> dict:
        result = await self._execute_spec_payload_result(
            spec_payload,
            query,
            skip_host_mount_validation=skip_host_mount_validation,
            trusted_read_only_mounts=trusted_read_only_mounts,
        )
        return self._serialize_result(result)

    async def _execute_spec_payload_result(
        self,
        spec_payload: dict,
        query: pipeline_query.Query,
        *,
        skip_host_mount_validation: bool = False,
        trusted_read_only_mounts: list[dict] | None = None,
        prepare_artifacts: bool = True,
    ) -> BoxExecutionResult:
        """Execute within the bound Workspace and preserve the raw result for file transfers."""
        timing_started = time.perf_counter()
        if not self._available:
            raise BoxError(
                'Box runtime is not available. Configure an available Box backend before using Box features.'
            )
        from .runner import binding_for

        binding = binding_for(query)
        if trusted_read_only_mounts is None:
            trusted_read_only_mounts = binding.read_only_mounts
        if spec_payload.get('session_id') not in (None, '', binding.session_id):
            raise BoxValidationError('session_id must match the bound Box')
        backend = binding.spec.get('backend')
        e2b_config = binding.spec.get('e2b_config')
        spec_payload = {**binding.spec, **spec_payload, 'session_id': binding.session_id}
        spec_payload.pop('expected_session_generation', None)
        spec_payload.pop('local_mounts', None)
        if binding.spec.get('local_mounts'):
            spec_payload['local_mounts'] = binding.spec['local_mounts']
        if binding.session_generation is not None:
            spec_payload['expected_session_generation'] = binding.session_generation
        spec_payload.pop('backend', None)
        spec_payload.pop('e2b_config', None)
        execution_context = await self._validated_execution_context(self._query_execution_context(query))
        placement_ms = (time.perf_counter() - timing_started) * 1000
        artifact_mounts = []
        if prepare_artifacts and self.file_transfer_mode == 'network':
            from ..provider.tools.loaders.skill import get_activated_skills

            revisions = dict.fromkeys(
                str(skill.get('revision') or '') for skill in get_activated_skills(query).values()
            )
            if '' in revisions:
                raise BoxValidationError('Runtime artifacts require an explicit pinned revision')
            artifact_mounts = [{'content_digest': revision} for revision in revisions]
        spec_payload = self._managed_policy_payload(
            execution_context,
            spec_payload,
            trusted_read_only_mounts=trusted_read_only_mounts,
            trusted_artifact_mounts=artifact_mounts,
        )
        await self._require_validated_workspace_sandbox(execution_context)
        if spec_payload.get('host_path') in (None, ''):
            tenant_workspace = self._tenant_workspace(execution_context)
            if tenant_workspace is not None:
                spec_payload['host_path'] = tenant_workspace
                if self.shares_filesystem_with_box:
                    os.makedirs(tenant_workspace, exist_ok=True)
        if backend is not None:
            spec_payload['backend'] = backend
        if e2b_config is not None:
            spec_payload['e2b_config'] = e2b_config
        spec_payload = self._apply_workspace_limits(spec_payload, getattr(query, '_sandbox_limits', {}) or {})
        try:
            spec = self.build_spec(spec_payload, skip_host_mount_validation=skip_host_mount_validation)
        except BoxError as exc:
            self._record_error(exc, query)
            raise
        self.ap.logger.info(
            'LangBot Box request: '
            f'query_id={query.query_id} '
            f'spec={json.dumps(self._summarize_spec(spec), ensure_ascii=False)}'
        )
        try:
            await self._enforce_workspace_quota(spec, phase='before execution')
        except BoxError as exc:
            self._record_error(exc, query)
            raise
        telemetry_features.increment(self.ap, 'sandbox', 'execs', query=query)
        prepare_ms = (time.perf_counter() - timing_started) * 1000
        rpc_started = time.perf_counter()
        artifact_prepare_ms = 0.0
        artifact_cache_miss = False
        try:
            try:
                result = await self.client.execute(
                    spec,
                    action_context=self._action_context(execution_context),
                )
            except BoxError as exc:
                if not artifact_mounts:
                    raise
                from langbot_plugin.box.errors import BoxArtifactNotPreparedError

                if not isinstance(exc, BoxArtifactNotPreparedError):
                    raise
                artifact_cache_miss = True
                artifact_prepare_started = time.perf_counter()
                await self.prepare_execution_artifacts(query, execution_context, on_cache_miss=True)
                artifact_prepare_ms = (time.perf_counter() - artifact_prepare_started) * 1000
                result = await self.client.execute(spec, action_context=self._action_context(execution_context))
            rpc_ms = (time.perf_counter() - rpc_started) * 1000
            # A placement may be cut over while a long-running sandbox call is
            # in flight.  Never accept a result produced by the superseded
            # generation.  Runtime-side generation fencing prevents new work;
            # this second Core check closes the response race.
            post_started = time.perf_counter()
            await self._validated_execution_context(execution_context)
        except BoxError as exc:
            self._record_error(exc, query)
            raise
        try:
            await self._enforce_workspace_quota(spec, phase='after execution')
        except BoxError as exc:
            await self._cleanup_exceeded_session(execution_context, spec)
            self._record_error(exc, query)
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
        *,
        read_only_mounts: list[dict] | None = None,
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

        return await self.execute_spec_payload(
            spec_payload,
            query,
            trusted_read_only_mounts=read_only_mounts,
        )

    async def execute_in_context(
        self,
        context: TenantContext,
        spec_payload: dict,
        *,
        skip_host_mount_validation: bool = False,
        selected_backend: str | None = None,
        selected_e2b_config: dict | None = None,
        selected_limits: dict | None = None,
    ) -> BoxExecutionResult:
        """Execute trusted internal Box work inside one Workspace namespace."""

        execution_context = await self._validated_execution_context(context)
        payload = self._managed_policy_payload(execution_context, spec_payload)
        await self._require_validated_workspace_sandbox(execution_context)
        if payload.get('host_path') in (None, ''):
            tenant_workspace = self._tenant_workspace(execution_context)
            if tenant_workspace is not None:
                payload['host_path'] = tenant_workspace
                if self.shares_filesystem_with_box:
                    os.makedirs(tenant_workspace, exist_ok=True)
        payload = await self._workspace_backend_payload(
            execution_context,
            payload,
            backend=selected_backend,
            e2b_selection=selected_e2b_config,
            limits_selection=selected_limits,
        )
        spec = self.build_spec(payload, skip_host_mount_validation=skip_host_mount_validation)
        await self._enforce_workspace_quota(spec, phase='before execution')
        result = await self.client.execute(spec, action_context=self._action_context(execution_context))
        await self._validated_execution_context(execution_context)
        try:
            await self._enforce_workspace_quota(spec, phase='after execution')
        except BoxError:
            await self._cleanup_exceeded_session(execution_context, spec)
            raise
        return result

    # ── Attachment passthrough (inbound / outbound) ──────────────────
    #
    # IM/webchat attachments (images, voices, files) reach the LLM as
    # multimodal content, but historically never landed on the sandbox
    # filesystem, so the agent's exec/read/write tools could not operate on
    # them. Conversely, files the agent produced inside the sandbox were
    # never surfaced back to the user. These two helpers close both gaps:
    #
    #   inbound  : message_chain attachments -> /workspace/inbox/<query_id>/
    #   outbound : /workspace/outbox/<query_id>/ -> reply MessageChain
    #
    # Transfer prefers DIRECT HOST FILESYSTEM access to the bind-mounted
    # workspace (default_workspace on the host maps to /workspace inside the
    # container), which has no size limit. This covers the local docker /
    # nsjail / stdio backends. For backends where the workspace is NOT visible
    # on the LangBot host (E2B, an external remote runtime.endpoint), it falls
    # back to a base64-through-exec round-trip. The exec channel can only move
    # small files reliably — the docker backend passes the command as a single
    # argv (ARG_MAX) and exec stdout is truncated by output_limit_chars — so
    # the host path is strongly preferred and used whenever available.

    INBOX_MOUNT_DIR = '/workspace/inbox'
    OUTBOX_MOUNT_DIR = '/workspace/outbox'
    INBOX_SUBDIR = 'inbox'
    OUTBOX_SUBDIR = 'outbox'
    # Hard cap on a single attachment. The HTTP upload endpoints already cap
    # uploads at 10MiB; keep parity.
    _ATTACHMENT_MAX_BYTES = 10 * _MIB
    _ATTACHMENT_MAX_FILES = 20
    _ATTACHMENT_MAX_TOTAL_BYTES = 50 * _MIB
    # Conservative cap for the exec FALLBACK path only (ARG_MAX / stdout
    # truncation). The host-filesystem path has no such limit.
    _EXEC_FALLBACK_MAX_BYTES = 256 * 1024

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

    def _host_query_dir(self, subdir: str, query: pipeline_query.Query) -> str | None:
        """Host path for ``/workspace/<subdir>/<query_id>`` when LangBot can
        access the bind-mounted workspace directly, else ``None``.

        ``default_workspace`` is the host directory bind-mounted to
        ``/workspace`` for the local docker/nsjail backends and shared
        outright in stdio mode, so a file written there by LangBot is visible
        to the sandbox (and vice-versa). It is ``None`` / not a local dir for
        E2B and remote runtimes, where we must fall back to the exec channel.
        """
        # secure_fs relies on POSIX openat/O_NOFOLLOW. On Windows use the
        # sandbox execution channel rather than misclassifying EACCES as a link.
        if os.open not in os.supports_dir_fd or not hasattr(os, 'O_NOFOLLOW'):
            return None
        root = self._tenant_workspace(self._query_execution_context(query))
        if not root or not os.path.isdir(root) or os.path.islink(root):
            return None
        return os.path.join(root, subdir, self._attachment_query_key(query))

    async def _purge_attachment_dirs(self) -> None:
        """Remove leftover inbox/outbox directories on startup.

        ``query_id`` is a process-local counter (see pipeline query pool) that
        resets to 0 on every restart, so per-query attachment directories from
        a previous process would otherwise be silently reused — leaking a prior
        run's inbound files and re-sending stale outbound files.

        Tenant workspaces live below ``default_workspace/tenants``. Startup has
        no authenticated Workspace context, so cleanup is deliberately limited
        to direct host-filesystem deletion. It must never issue an unscoped Box
        exec merely to remove root-owned container output.
        """
        if self.file_transfer_mode == 'network':
            return

        root = self.default_workspace
        if not root or not os.path.isdir(root):
            return

        host_survivors: list[str] = []

        def _host_purge() -> list[str]:
            candidates: list[tuple[str, str]] = [
                (root, self.INBOX_SUBDIR),
                (root, self.OUTBOX_SUBDIR),
            ]
            tenants_root = os.path.join(root, 'tenants')
            if os.path.isdir(tenants_root):
                with os.scandir(tenants_root) as tenant_entries:
                    for tenant_entry in tenant_entries:
                        if not tenant_entry.is_dir(follow_symlinks=False):
                            continue
                        candidates.extend(
                            [
                                (tenant_entry.path, self.INBOX_SUBDIR),
                                (tenant_entry.path, self.OUTBOX_SUBDIR),
                            ]
                        )
            survivors: list[str] = []
            for candidate_root, subdir in candidates:
                path = os.path.join(candidate_root, subdir)
                try:
                    secure_fs.purge_subdirectory(candidate_root, subdir)
                except OSError:
                    if os.path.lexists(path):
                        survivors.append(path)
            return survivors

        try:
            host_survivors = await asyncio.to_thread(_host_purge)
        except Exception as exc:  # pragma: no cover - defensive
            self.ap.logger.warning(f'Host-side purge of sandbox attachment dirs failed: {exc}')
            host_survivors = [self.INBOX_SUBDIR, self.OUTBOX_SUBDIR]

        if not host_survivors:
            self.ap.logger.info('Purged leftover sandbox attachment dirs from a previous process.')
            return

        self.ap.logger.warning(
            'Could not purge root-owned sandbox attachment directories from the host; '
            'skipping an unsafe unscoped Box exec because startup has no trusted '
            f'Workspace context: {host_survivors}'
        )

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
    async def _component_to_bytes(component) -> tuple[bytes, str] | None:
        """Best-effort extraction of (bytes, mime) from a platform component.

        Handles base64, http(s) url and local path sources. Returns None when
        no payload can be resolved.
        """
        from ..agent.runner.input_media import read_component_bytes

        return await read_component_bytes(component, max_bytes=BoxService._ATTACHMENT_MAX_BYTES)

    async def _write_files_into_sandbox(
        self,
        query: pipeline_query.Query,
        subdir: str,
        target_mount_dir: str,
        files: list[tuple[str, bytes]],
    ) -> list[str]:
        """Write *files* (name, bytes) into the per-query directory.

        Prefers a direct host-filesystem write to the bind-mounted workspace
        (no size limit). Falls back to a base64-through-exec round-trip only
        when the workspace is not visible on the LangBot host (E2B / remote).
        Returns the list of in-sandbox paths actually written.
        """
        if not files:
            return []

        if self.network_file_transfer:
            return await self._write_files_network(query, target_mount_dir, files)

        host_dir = self._host_query_dir(subdir, query)
        if host_dir is not None:
            return await asyncio.to_thread(self._write_files_host, host_dir, target_mount_dir, files)

        return await self._write_files_via_exec(query, target_mount_dir, files)

    async def _write_files_network(self, query, target_dir, files):
        from .runner import binding_for

        binding = binding_for(query)
        if (
            len(files) > self._ATTACHMENT_MAX_FILES
            or sum(len(data) for _, data in files) > self._ATTACHMENT_MAX_TOTAL_BYTES
        ):
            raise BoxValidationError('Input attachments exceed the file count or total size limit')
        names = [secure_fs._component(name) for name, _ in files]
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
            and self.build_spec(
                {'session_id': binding.session_id, **binding.spec}, skip_host_mount_validation=True
            ).host_path_mode
            == BoxHostMountMode.READ_ONLY
        ):
            raise BoxValidationError(
                'Network export requires a writable workspace for temporary snapshots; '
                'use a writable profile or legacy file transfer'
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

        if self.file_transfer_mode != 'network':
            raise BoxValidationError('Network Skill draft export requires box.file_transfer_mode=network')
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
            self.build_spec(
                {'session_id': binding.session_id, **binding.spec}, skip_host_mount_validation=True
            ).host_path_mode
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

    async def _read_outbox_network(self, query):
        from .sandbox_files import outbox_script

        script = outbox_script(
            self.OUTBOX_MOUNT_DIR,
            self._attachment_query_key(query),
            operation='list',
            max_file_bytes=self._ATTACHMENT_MAX_BYTES,
            max_files=self._ATTACHMENT_MAX_FILES,
            max_total_bytes=self._ATTACHMENT_MAX_TOTAL_BYTES,
        )
        metadata = await self._file_metadata(query, script)
        paths = []
        prefix = f'{self.OUTBOX_MOUNT_DIR}/{self._attachment_query_key(query)}/'
        for item in metadata:
            if not isinstance(item, dict) or not isinstance(item.get('name'), str):
                raise export_error('invalid_response')
            name = item['name']
            for component in name.split('/'):
                secure_fs._component(component)
            paths.append(prefix + name)
        entries = await self._read_selected_files_network(query, paths)
        for entry in entries:
            entry['name'] = entry['name'][len(prefix) :]
            entry['b64'] = base64.b64encode(entry.pop('content')).decode('ascii')
        return entries

    def _write_files_host(
        self,
        host_dir: str,
        target_mount_dir: str,
        files: list[tuple[str, bytes]],
    ) -> list[str]:
        """Write attachments straight onto the bind-mounted host directory.

        Recreates the per-query directory from scratch so a reused query_id
        (the webchat session uses small sequential ids) never inherits stale
        files from an earlier turn.
        """
        query_key = os.path.basename(host_dir)
        subdir = os.path.basename(os.path.dirname(host_dir))
        tenant_root = os.path.dirname(os.path.dirname(host_dir))
        try:
            secure_fs.write_files(tenant_root, subdir, query_key, files)
        except secure_fs.UnsafeWorkspacePathError as exc:
            raise BoxValidationError('Sandbox attachment path contains an unsafe symbolic link') from exc
        written: list[str] = []
        for name, _data in files:
            written.append(f'{target_mount_dir}/{name}')
        return written

    async def _write_files_via_exec(
        self,
        query: pipeline_query.Query,
        target_dir: str,
        files: list[tuple[str, bytes]],
    ) -> list[str]:
        """Fallback: ship files into the sandbox over the exec channel.

        Only used for backends without host-filesystem access (E2B / remote).
        Each file is base64-decoded inside the sandbox. Files larger than the
        conservative exec cap are skipped (ARG_MAX / stdout limits).
        """
        import base64 as _b64
        import json as _json

        manifest = []
        for name, data in files:
            if len(data) > self._EXEC_FALLBACK_MAX_BYTES:
                self.ap.logger.warning(
                    f'Attachment "{name}" ({len(data)} bytes) exceeds the exec-channel '
                    f'fallback limit ({self._EXEC_FALLBACK_MAX_BYTES} bytes); skipping. '
                    f'Configure a host-shared workspace to transfer large files.'
                )
                continue
            manifest.append({'name': name, 'b64': _b64.b64encode(data).decode('ascii')})
        if not manifest:
            return []

        manifest_b64 = _b64.b64encode(_json.dumps(manifest).encode('utf-8')).decode('ascii')
        script = (
            'import base64, json, os, shutil\n'
            f'target = {target_dir!r}\n'
            'shutil.rmtree(target, ignore_errors=True)\n'
            'os.makedirs(target, exist_ok=True)\n'
            f'manifest = json.loads(base64.b64decode({manifest_b64!r}))\n'
            'written = []\n'
            'for item in manifest:\n'
            "    p = os.path.join(target, item['name'])\n"
            "    with open(p, 'wb') as f:\n"
            "        f.write(base64.b64decode(item['b64']))\n"
            '    written.append(p)\n'
            'print(json.dumps(written))\n'
        )
        result = await self.execute_tool(
            {'command': f"python3 - <<'LBPY'\n{script}\nLBPY", 'timeout_sec': 120},
            query,
        )
        if not result.get('ok'):
            self.ap.logger.warning(
                f'Failed to write inbound attachments into sandbox via exec: '
                f'query_id={query.query_id} stderr={result.get("stderr", "")[:200]}'
            )
            return []
        try:
            return _json.loads(str(result.get('stdout') or '').strip().splitlines()[-1])
        except Exception:
            return []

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
                payload = await self._component_to_bytes(component)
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

    async def collect_outbound_attachments(self, query: pipeline_query.Query, *, clear: bool = True) -> list[dict]:
        """Collect files the agent produced in the sandbox outbox.

        Read regular files within the configured attachment limits from the
        current run's outbox. Private container output uses the bound sandbox
        channel; invalid or truncated responses retain the files. Clear a
        successful collection and return ``{type, name, base64}`` descriptors.
        Read and traversal limits fail without clearing output. Runner export
        defers cleanup until its cumulative run limits have also been checked.
        """
        if not self._available:
            if not clear:
                raise BoxError('Box runtime is not available; output files were retained')
            return []
        if self._cloud_managed:
            await self.require_workspace_sandbox(self._query_execution_context(query))

        host_dir = None if self.network_file_transfer else self._host_query_dir(self.OUTBOX_SUBDIR, query)
        try:
            if self.network_file_transfer:
                entries = await self._read_outbox_network(query)
            elif host_dir is not None:
                try:
                    entries = await asyncio.to_thread(self._read_outbox_host, host_dir)
                except PermissionError:
                    # Root-owned container output can be unreadable to Core.
                    # Retry the complete read inside the already-bound Box.
                    entries = await self._read_outbox_via_exec(query)
            else:
                entries = await self._read_outbox_via_exec(query)
        except OSError as exc:
            raise BoxError('Failed to read sandbox outbox; output files were retained') from exc

        attachments = self._classify_outbound_entries(entries, include_source_path=not clear)

        # A successful empty read still clears stale state, but an incomplete
        # read must never reach cleanup. Export can be retried after the failure.
        if clear:
            await self._clear_outbox(query, host_dir)
        if attachments:
            self.ap.logger.info(
                f'Collected {len(attachments)} outbound attachment(s) from sandbox: query_id={query.query_id}'
            )
        return attachments

    async def clear_outbound_attachments(self, query: pipeline_query.Query) -> None:
        """Clear output after a complete read has been accepted by the Runner."""
        host_dir = None if self.network_file_transfer else self._host_query_dir(self.OUTBOX_SUBDIR, query)
        await self._clear_outbox(query, host_dir)

    def _read_outbox_host(self, host_dir: str) -> list[dict]:
        """Read outbox files straight off the bind-mounted host directory."""
        import base64 as _b64

        query_key = os.path.basename(host_dir)
        subdir = os.path.basename(os.path.dirname(host_dir))
        tenant_root = os.path.dirname(os.path.dirname(host_dir))
        try:
            files = secure_fs.read_regular_files(
                tenant_root,
                subdir,
                query_key,
                max_file_bytes=self._ATTACHMENT_MAX_BYTES,
                max_files=self._ATTACHMENT_MAX_FILES,
                max_total_bytes=self._ATTACHMENT_MAX_TOTAL_BYTES,
            )
        except secure_fs.UnsafeWorkspacePathError as exc:
            raise BoxValidationError('Sandbox outbox contains an unsafe symbolic link') from exc
        except secure_fs.WorkspaceReadLimitError as exc:
            raise export_error(
                exc.kind, limit=exc.limit, actual=exc.actual, path=exc.path, lower_bound=exc.lower_bound
            ) from exc
        return [{'name': name, 'b64': _b64.b64encode(data).decode('ascii')} for name, data in files]

    async def _read_outbox_via_exec(self, query: pipeline_query.Query, paths=None) -> list[dict]:
        """Fallback: read the outbox over the exec channel (E2B / remote).

        Use the same Workspace-scoped execution path as tools, retaining raw
        stdout because base64 payloads can exceed the display truncation limit.
        """
        import base64
        import binascii
        from .sandbox_files import outbox_script

        max_file_bytes = self._ATTACHMENT_MAX_BYTES
        max_files = self._ATTACHMENT_MAX_FILES
        max_total_bytes = self._ATTACHMENT_MAX_TOTAL_BYTES
        script = outbox_script(
            self.OUTBOX_MOUNT_DIR,
            self._attachment_query_key(query),
            operation='read',
            max_file_bytes=max_file_bytes,
            max_files=max_files,
            max_total_bytes=max_total_bytes,
        )
        if paths is not None:
            from .selected_files import selected_files_script

            script = selected_files_script(paths, max_file_bytes=max_file_bytes, max_total_bytes=max_total_bytes)
        spec_payload: dict = {
            'cmd': f"python3 - <<'LBPY'\n{script}\nLBPY",
            'timeout_sec': 120,
            'session_id': self.resolve_box_session_id(query),
        }
        try:
            result = await self._execute_spec_payload_result(spec_payload, query)
        except BoxError:
            raise
        except Exception as exc:
            raise BoxError('Failed to read sandbox outbox; output files were retained') from exc
        if not result.ok:
            failure = script_export_error(
                result.stderr or '',
                result.exit_code,
                {
                    'file_bytes': max_file_bytes,
                    'collection_bytes': max_total_bytes,
                    'file_count': max_files,
                    'depth': 8,
                    'entries': 512,
                    'directories': 64,
                },
                selected_paths=paths,
            )
            if failure is not None:
                raise failure
            raise BoxValidationError(
                f'Failed to read sandbox outbox or selected files (exit code {result.exit_code}); '
                f'output files were retained: {(result.stderr or "")[-4000:]}'
            )
        truncated = transport_export_error(result.stdout)
        if truncated is not None:
            raise truncated
        try:
            entries = json.loads(result.stdout)
            if not isinstance(entries, list) or len(entries) > max_files:
                raise ValueError('Invalid file list')
            requested_paths = {}
            for path in paths or []:
                # E2B rewrites logical workspace paths in the executed reader script.
                exported_path = path
                if result.backend_name == 'e2b' and path.startswith('/workspace/'):
                    exported_path = '/home/user/workspace/' + path[len('/workspace/') :]
                if exported_path in requested_paths:
                    raise ValueError('Duplicate exported path')
                requested_paths[exported_path] = path
            total_bytes = 0
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get('name'), str):
                    raise ValueError('Invalid file entry')
                if paths is None and entry['name'].startswith('/'):
                    raise ValueError('Expected a relative outbox path')
                if paths is not None:
                    if entry['name'] not in requested_paths:
                        raise ValueError('Unexpected exported path')
                    entry['name'] = requested_paths[entry['name']]
                for component in entry['name'].lstrip('/').split('/'):
                    secure_fs._component(component)
                encoded = entry.get('b64')
                if not isinstance(encoded, str) or len(encoded) > 4 * ((max_file_bytes + 2) // 3):
                    raise ValueError('Invalid file payload')
                size = len(base64.b64decode(encoded, validate=True))
                total_bytes += size
                if size > max_file_bytes or total_bytes > max_total_bytes:
                    raise ValueError('File payload exceeds export limits')
        except (TypeError, ValueError, OSError, binascii.Error) as exc:
            raise export_error('invalid_response') from exc
        return entries

    async def collect_selected_files(self, query, paths):
        if not self._available:
            raise BoxError('Box runtime is not available')
        if self.network_file_transfer:
            entries = await self._read_selected_files_network(query, paths)
        else:
            entries = await self._read_outbox_via_exec(query, paths)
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

    async def _clear_outbox(self, query: pipeline_query.Query, host_dir: str | None) -> None:
        """Empty the per-query outbox after collection.

        Tries a host-side ``rmtree`` first (fast, no container round-trip).
        Outbox files are created by the sandbox container as root over the
        bind-mount, so when LangBot runs as a non-root user the host delete
        fails silently and the files survive — they would then be re-collected
        on the next turn that reuses the same query_id. So if anything survives
        the host delete, clear it from *inside* the sandbox via exec, where the
        container's root can remove its own files. Best-effort: never raise
        into the pipeline.
        """
        target_dir = f'{self.OUTBOX_MOUNT_DIR}/{self._attachment_query_key(query)}'

        if host_dir is not None:

            def _clear() -> bool:
                query_key = os.path.basename(host_dir)
                subdir = os.path.basename(os.path.dirname(host_dir))
                tenant_root = os.path.dirname(os.path.dirname(host_dir))
                try:
                    secure_fs.reset_directory(tenant_root, subdir, query_key)
                    return False
                except secure_fs.UnsafeWorkspacePathError:
                    raise
                except OSError:
                    return True

            try:
                survived = await asyncio.to_thread(_clear)
            except secure_fs.UnsafeWorkspacePathError as exc:
                self.ap.logger.warning(f'Failed to clear unsafe sandbox outbox {target_dir}: {exc}')
                return
            if not survived:
                return
            # Root-owned container files survived the host delete — fall through.

        try:
            from .sandbox_files import outbox_script

            script = outbox_script(
                self.OUTBOX_MOUNT_DIR,
                self._attachment_query_key(query),
                operation='clear',
                max_file_bytes=self._ATTACHMENT_MAX_BYTES,
                max_files=self._ATTACHMENT_MAX_FILES,
                max_total_bytes=self._ATTACHMENT_MAX_TOTAL_BYTES,
            )
            result = await self.execute_tool(
                {'command': f"python3 - <<'LBPY'\n{script}\nLBPY", 'timeout_sec': 30},
                query,
            )
            if not result.get('ok'):
                raise BoxValidationError('Sandbox outbox cleanup failed')
        except Exception as exc:
            self.ap.logger.warning(f'Failed to clear sandbox outbox {target_dir}: {exc}')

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
        self._available = False
        self._runtime_backend_info = None
        reconnect_task = self._reconnect_task
        self._reconnect_task = None
        if reconnect_task is not None and reconnect_task is not asyncio.current_task():
            reconnect_task.cancel()
            await asyncio.gather(reconnect_task, return_exceptions=True)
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
            raise RuntimeError('Sandbox is unavailable; inspect sandbox status')
        return await self.client.get_sessions(action_context=self._action_context(execution_context))

    async def get_storage_analysis(self, context: TenantContext) -> dict:
        """Return Workspace-scoped storage measured by the Box Runtime."""

        if not self._enabled:
            raise BoxError('Box runtime is disabled')
        if not self._available:
            raise BoxError(self._connector_error or 'Box runtime is not available')
        execution_context = await self._validated_execution_context(context)
        return await self.client.get_storage_analysis(action_context=self._action_context(execution_context))

    def build_spec(self, spec_payload: dict, skip_host_mount_validation: bool = False) -> BoxSpec:
        spec_payload = dict(spec_payload)
        if self.file_transfer_mode == 'network' and spec_payload.get('host_path'):
            raise BoxValidationError('Host filesystem mounts require legacy file transfer mode')
        spec_payload.setdefault('env', {})
        if self.default_env:
            merged_env = dict(self.default_env)
            merged_env.update(spec_payload.get('env') or {})
            spec_payload['env'] = merged_env
        if spec_payload.get('host_path') in (None, '') and self.default_workspace is not None:
            spec_payload['host_path'] = self.default_workspace
        if spec_payload.get('workspace_quota_mb') in (None, '') and self.workspace_quota_mb is not None:
            spec_payload['workspace_quota_mb'] = self.workspace_quota_mb

        # Global custom image overrides profile default (but not caller-specified image)
        if self.custom_image and 'image' not in spec_payload:
            spec_payload['image'] = self.custom_image

        self._apply_profile(spec_payload)
        try:
            spec = BoxSpec.model_validate(spec_payload)
        except pydantic.ValidationError as exc:
            first_error = exc.errors()[0]
            raise BoxValidationError(first_error.get('msg', 'invalid box arguments')) from None

        # Inherited defaults must respect explicit administrator ceilings too.
        configured_caps = _get_box_config(self.ap).get('workspace_limit_caps') or {}
        caps = self.workspace_limit_caps()
        if configured_caps and 'backend' not in BoxSpec.model_fields:
            raise BoxValidationError('Workspace sandbox limits require an upgraded Box SDK and Runtime')
        updates = {}
        for key in configured_caps:
            field = 'workspace_max_sessions' if key == 'max_sessions' else key
            if (
                spec.backend == 'e2b'
                and key not in ('timeout_sec', 'max_sessions', 'idle_ttl_sec')
                and not (self.file_transfer_mode == 'network' and key == 'workspace_quota_mb')
            ):
                continue
            raw = getattr(spec, field)
            if key in self.profile.locked and raw is not None and raw > caps[key]:
                raise BoxValidationError('Deployment profile exceeds workspace limit caps')
            updates[field] = min(raw, caps[key]) if raw is not None and raw > 0 else caps[key]
        spec = spec.model_copy(update=updates)

        if (
            not self._cloud_managed
            and self.network_file_transfer
            and spec.backend == 'e2b'
            and spec.host_path_mode == BoxHostMountMode.READ_WRITE
        ):
            # Network transfers own writable E2B data; a host mirror resurrects deleted files.
            spec = spec.model_copy(update={'host_path': None, 'host_path_mode': BoxHostMountMode.NONE})

        if not skip_host_mount_validation:
            self._validate_host_mount(spec)
        return spec

    async def resolve_workspace_selection(self, context: TenantContext) -> dict:
        from .settings import get_settings

        timing_started = time.perf_counter()
        saved = await get_settings(self.ap, require_workspace_uuid(context))
        settings_ms = (time.perf_counter() - timing_started) * 1000
        if 'backend' not in BoxSpec.model_fields:
            if any(saved.values()):
                raise BoxValidationError('Workspace sandbox settings require an upgraded Box SDK and Runtime')
            return {'backend': None, 'e2b': {}, 'limits': {}}
        backend = saved['backend']
        backend_info_ms = 0.0
        backend_cache_hit = False
        if backend is None and self._available:
            async with self._runtime_backend_info_lock:
                if self._runtime_backend_info is None:
                    backend_started = time.perf_counter()
                    backend_info = await self.client.get_backend_info()
                    backend_info_ms = (time.perf_counter() - backend_started) * 1000
                    if backend_info.get('available') is True and backend_info.get('name'):
                        self._runtime_backend_info = dict(backend_info)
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
        return {'backend': backend, 'e2b': saved['e2b'] or {}, 'limits': saved.get('limits') or {}}

    async def resolve_workspace_backend(self, context: TenantContext) -> str | None:
        return (await self.resolve_workspace_selection(context))['backend']

    def _deployment_e2b_config(self) -> dict:
        config = _get_box_config(self.ap).get('e2b') or {}
        return {
            'api_url': os.getenv('E2B_API_URL') or config.get('api_url', ''),
            'sandbox_url': os.getenv('E2B_SANDBOX_URL') or config.get('sandbox_url', ''),
            'api_key': os.getenv('E2B_API_KEY') or config.get('api_key', ''),
            'template': config.get('template') or 'base',
        }

    async def _prepare_e2b_config(self, context: TenantContext, draft: dict) -> E2BConnectionConfig:
        from .settings import get_settings

        if 'backend' not in BoxSpec.model_fields:
            raise BoxValidationError('Workspace sandbox settings require an upgraded Box SDK and Runtime')
        from langbot_plugin.box.models import E2BConnectionConfig

        if self._cloud_managed:
            raise BoxValidationError('Custom E2B configuration is restricted by platform policy')
        if not isinstance(draft, dict) or set(draft) - {'api_url', 'sandbox_url', 'api_key', 'template'}:
            raise BoxValidationError('Invalid E2B connection configuration')
        entry = (await get_settings(self.ap, context.workspace_uuid))['e2b']
        current = entry['config'] if entry else self._deployment_e2b_config()
        config = {**current, **draft}
        if not draft.get('api_key'):
            if any(
                str(config.get(key, '')).strip().rstrip('/') != str(current.get(key, '')).strip().rstrip('/')
                for key in ('api_url', 'sandbox_url')
            ):
                raise BoxValidationError('A new API key is required when E2B addresses change')
            config['api_key'] = current.get('api_key', '')
        try:
            return E2BConnectionConfig.model_validate(config)
        except (pydantic.ValidationError, ValueError):
            raise BoxValidationError('Provide valid E2B API URL, sandbox URL and API key') from None

    def workspace_limit_caps(self) -> dict:
        config = _get_box_config(self.ap)
        defaults = {
            'timeout_sec': self.profile.max_timeout_sec,
            'idle_ttl_sec': 86400,
            'max_sessions': config.get('limits', {}).get('max_sessions', 64),
            'cpus': 8.0,
            'memory_mb': 8192,
            'pids_limit': 1024,
            'workspace_quota_mb': 10240,
        }
        from .settings import WorkspaceLimits

        try:
            configured = WorkspaceLimits.model_validate(config.get('workspace_limit_caps') or {}).model_dump(
                exclude_none=True
            )
        except pydantic.ValidationError:
            raise BoxValidationError('Invalid deployment workspace limit caps') from None
        for key, value in configured.items():
            defaults[key] = min(defaults[key], value) if key in ('timeout_sec', 'max_sessions') else value
        return defaults

    def _limit_capabilities(self, item: dict) -> dict:
        capabilities = dict(item.get('limit_capabilities') or {})
        if self._cloud_managed:
            return dict.fromkeys(self.workspace_limit_caps(), False)
        for key in getattr(self.profile, 'locked', ()):
            capabilities[key] = False
        capabilities['workspace_quota_mb'] = (
            (item['name'] in ('docker', 'nsjail') and self.shares_filesystem_with_box)
            or (item['name'] == 'e2b' and capabilities.get('workspace_quota_mb') is True)
        ) and 'workspace_quota_mb' not in self.profile.locked
        return capabilities

    def _prepare_limits(self, limits: dict, backend: str, settings: dict) -> dict:
        from .settings import WorkspaceLimits

        try:
            values = WorkspaceLimits.model_validate(limits).model_dump(exclude_none=True)
        except pydantic.ValidationError:
            raise BoxValidationError('Invalid workspace sandbox limits') from None
        item = next((item for item in settings['backends'] if item['name'] == backend), {})
        capabilities = item.get('limit_capabilities') or {}
        for key, value in values.items():
            if not capabilities.get(key):
                raise BoxValidationError(f'{key} is not supported by this backend or deployment policy')
            if value > self.workspace_limit_caps()[key]:
                raise BoxValidationError(f'{key} exceeds the deployment limit')
        return values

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

    async def get_workspace_backend_settings(
        self,
        context: TenantContext,
        *,
        refresh: bool = False,
        e2b_draft: dict | None = None,
        e2b_model: E2BConnectionConfig | None = None,
        validate_e2b_template: bool = False,
    ) -> dict:
        from .settings import get_settings

        await self._validated_execution_context(context)
        if 'backend' not in BoxSpec.model_fields:
            raise BoxValidationError('Workspace sandbox settings require an upgraded Box SDK and Runtime')
        from langbot_plugin.box.models import E2BConnectionConfig

        saved = await get_settings(self.ap, context.workspace_uuid)
        entry = saved['e2b']
        private = entry['config'] if entry else self._deployment_e2b_config()
        model = (
            e2b_model
            if e2b_model is not None
            else await self._prepare_e2b_config(context, e2b_draft)
            if e2b_draft is not None
            else E2BConnectionConfig.model_validate(entry['config'])
            if entry
            else None
        )
        if model is not None:
            private = model.model_dump()
        public = {key: private.get(key, '') for key in ('api_url', 'sandbox_url', 'template')}
        public.update(api_key_configured=bool(private.get('api_key')), source='workspace' if entry else 'deployment')
        backends = []
        if self._available:
            options = {'refresh': refresh, 'validate_e2b_template': validate_e2b_template}
            if model is not None:
                options['e2b_config'] = model
            backends = await self.client.get_backends(**options)
            self._record_managed_process_capabilities(backends)
            backends = [dict(item, limit_capabilities=self._limit_capabilities(item)) for item in backends]
            if self._cloud_managed:
                backends = [
                    dict(item, available=False, reason='policy_restricted')
                    if item['name'] != self._admission_policy.required_backend
                    else item
                    for item in backends
                ]
        effective = saved['backend'] or (
            (await self.client.get_backend_info()).get('name') if self._available else None
        )
        return {
            'backend': saved['backend'],
            'effective_backend': effective,
            'backends': backends,
            'enabled': self._enabled,
            'e2b': public,
            'e2b_configurable': not self._cloud_managed,
            'limits': (saved.get('limits') or {}).get('config', {}),
            'limit_caps': self.workspace_limit_caps(),
        }

    async def set_workspace_backend(
        self, context: TenantContext, backend: str, *, e2b_draft: dict | None = None, limits: dict | None = None
    ) -> dict:
        from .settings import SELECTABLE_BACKENDS, set_backend

        if backend not in SELECTABLE_BACKENDS:
            raise BoxValidationError('Unsupported sandbox backend')
        model = await self._prepare_e2b_config(context, e2b_draft) if e2b_draft is not None else None
        settings = await self.get_workspace_backend_settings(context, refresh=True, e2b_model=model)
        if not any(item['name'] == backend and item['available'] for item in settings['backends']):
            raise BoxValidationError('The selected sandbox backend is unavailable')
        values = limits if limits is not None else settings.get('limits', {})
        checked_limits = self._prepare_limits(values, backend, settings)
        await set_backend(
            self.ap,
            context.workspace_uuid,
            backend,
            e2b_config=model.model_dump() if model is not None else None,
            limits=checked_limits if limits is not None else None,
        )
        return await self.get_workspace_backend_settings(context)

    async def reset_workspace_backend(self, context: TenantContext) -> dict:
        from .settings import reset_settings

        await self._validated_execution_context(context)
        await reset_settings(self.ap, context.workspace_uuid)
        return {'reset': True}

    async def _workspace_backend_payload(
        self,
        context: TenantContext,
        payload: dict,
        *,
        backend: str | None = None,
        e2b_selection: dict | None = None,
        limits_selection: dict | None = None,
    ) -> dict:
        payload = dict(payload)
        if backend is None or limits_selection is None or (backend == 'e2b' and e2b_selection is None):
            selected = await self.resolve_workspace_selection(context)
            backend = backend or selected['backend']
            e2b_selection = selected['e2b'] if e2b_selection is None else e2b_selection
            limits_selection = selected.get('limits', {}) if limits_selection is None else limits_selection
        payload.pop('e2b_config', None)
        payload = self._apply_workspace_limits(payload, limits_selection or {})
        if limits_selection and limits_selection.get('config'):
            marker = '-limits-' + limits_selection['revision']
            if marker not in payload['session_id']:
                payload['session_id'] += marker
        if backend is not None:
            payload['backend'] = backend
            if backend == 'e2b':
                config = e2b_selection['config'] if e2b_selection else self._deployment_e2b_config()
                payload['image'] = config.get('template') or 'base'
            suffix = '-backend-' + backend
            if backend == 'e2b' and e2b_selection:
                payload['e2b_config'] = e2b_selection['config']
                suffix += '-' + e2b_selection['revision']
            if not self._cloud_managed and not payload['session_id'].endswith(suffix):
                payload['session_id'] += suffix
        return payload

    async def create_session(
        self,
        context: TenantContext,
        spec_payload: dict,
        *,
        skip_host_mount_validation: bool = False,
        trusted_read_only_mounts: list[dict] | None = None,
        selected_backend: str | None = None,
        selected_e2b_config: dict | None = None,
        selected_limits: dict | None = None,
        query=None,
    ) -> dict:
        execution_context = await self._validated_execution_context(context)
        artifact_mounts = await self.prepare_execution_artifacts(query, execution_context)
        spec_payload = self._managed_policy_payload(
            execution_context,
            spec_payload,
            trusted_read_only_mounts=trusted_read_only_mounts,
            trusted_artifact_mounts=artifact_mounts,
        )
        await self._require_validated_workspace_sandbox(execution_context)
        if spec_payload.get('host_path') in (None, ''):
            tenant_workspace = self._tenant_workspace(execution_context)
            if tenant_workspace is not None:
                spec_payload['host_path'] = tenant_workspace
                if self.shares_filesystem_with_box:
                    os.makedirs(tenant_workspace, exist_ok=True)
        spec_payload = await self._workspace_backend_payload(
            execution_context,
            spec_payload,
            backend=selected_backend,
            e2b_selection=selected_e2b_config,
            limits_selection=selected_limits,
        )
        spec = self.build_spec(spec_payload, skip_host_mount_validation=skip_host_mount_validation)
        return await self.client.create_session(spec, action_context=self._action_context(execution_context))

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
        cmd = spec.cmd.strip()
        if len(cmd) > 400:
            cmd = f'{cmd[:397]}...'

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
            'env_keys': sorted(spec.env.keys()),
            'cmd': cmd,
        }

    def _summarize_result(self, result: BoxExecutionResult) -> dict:
        stdout_preview = result.stdout[:200]
        stderr_preview = result.stderr[:200]
        if len(result.stdout) > 200:
            stdout_preview = f'{stdout_preview}...'
        if len(result.stderr) > 200:
            stderr_preview = f'{stderr_preview}...'

        return {
            'session_id': result.session_id,
            'backend': result.backend_name,
            'status': result.status.value,
            'exit_code': result.exit_code,
            'duration_ms': result.duration_ms,
            'stdout_preview': stdout_preview,
            'stderr_preview': stderr_preview,
        }

    def _local_config(self) -> dict:
        """Return ``box.local`` from instance config.

        Environment overrides are applied uniformly by
        ``LoadConfigStage._apply_env_overrides_to_config`` (e.g.
        ``BOX__LOCAL__HOST_ROOT``) before this is read, so no box-specific
        env parsing happens here.
        """
        return dict(_get_box_config(self.ap).get('local') or {})

    def _load_allowed_mount_roots(self) -> list[str]:
        configured_roots = self._local_config().get('allowed_mount_roots', [])
        # The unified env-override mechanism stores a brand-new key as a raw
        # string when the key is absent from config.yaml. Accept a
        # comma-separated string as well as a list so that
        # ``BOX__LOCAL__ALLOWED_MOUNT_ROOTS="/a,/b"`` keeps working even when
        # the config file has no ``box.local.allowed_mount_roots`` entry.
        if isinstance(configured_roots, str):
            configured_roots = [item.strip() for item in configured_roots.split(',') if item.strip()]

        normalized_roots: list[str] = []
        for root in configured_roots:
            root_value = str(root).strip()
            if not root_value:
                continue
            normalized_roots.append(os.path.realpath(os.path.abspath(root_value)))

        if not normalized_roots and self.host_root is not None:
            normalized_roots.append(self.host_root)

        return normalized_roots

    def _load_host_root(self) -> str | None:
        host_root = str(self._local_config().get('host_root', '')).strip()
        if not host_root:
            return None
        return os.path.realpath(os.path.abspath(host_root))

    def _load_default_workspace(self) -> str | None:
        default_workspace = str(self._local_config().get('default_workspace', '')).strip()
        if not default_workspace:
            if self.host_root is None:
                return None
            default_workspace = os.path.join(self.host_root, 'default')
        elif not os.path.isabs(default_workspace) and self.host_root is not None:
            default_workspace = os.path.join(self.host_root, default_workspace)
        return os.path.realpath(os.path.abspath(default_workspace))

    def _load_enabled(self) -> bool:
        """Read ``box.enabled`` (top-level, not ``box.local.*``). Default True
        — disabling is opt-in. Accepts bool, ``'true'``/``'false'`` strings,
        and the standard env-overridden truthy values that
        ``LoadConfigStage._apply_env_overrides_to_config`` produces."""
        raw = _get_box_config(self.ap).get('enabled', True)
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

    def _ensure_default_workspace(self):
        if self.default_workspace is None:
            return

        if not self.shares_filesystem_with_box:
            return

        if os.path.isdir(self.default_workspace):
            return

        if os.path.exists(self.default_workspace):
            raise BoxValidationError('box.local.default_workspace must point to a directory on the host')

        if not self.allowed_mount_roots:
            raise BoxValidationError(
                'box.local.default_workspace cannot be created because no allowed_mount_roots are configured'
            )

        for allowed_root in self.allowed_mount_roots:
            if _is_path_under(self.default_workspace, allowed_root):
                os.makedirs(self.default_workspace, exist_ok=True)
                return

        allowed_roots = ', '.join(self.allowed_mount_roots)
        raise BoxValidationError(f'box.local.default_workspace is outside allowed_mount_roots: {allowed_roots}')

    def _ensure_cloud_shared_workspace(self) -> None:
        """Require the Core-side view of the Cloud Box durable volume."""

        if self.default_workspace is None:
            raise BoxValidationError('Cloud Box requires box.local.default_workspace')
        if not os.path.isabs(self.default_workspace) or not os.path.isdir(self.default_workspace):
            raise BoxValidationError('Cloud Box shared default_workspace must be an existing absolute directory')
        if not os.access(self.default_workspace, os.R_OK | os.W_OK | os.X_OK):
            raise BoxValidationError('Cloud Box shared default_workspace must be writable by LangBot Core')
        if not self.allowed_mount_roots or not any(
            _is_path_under(self.default_workspace, allowed_root) for allowed_root in self.allowed_mount_roots
        ):
            raise BoxValidationError('Cloud Box shared default_workspace is outside allowed_mount_roots')

    def _validate_host_mount(self, spec: BoxSpec):
        if spec.host_path is None:
            return

        host_path = os.path.realpath(spec.host_path)
        if self.shares_filesystem_with_box and not os.path.isdir(host_path):
            raise BoxValidationError('host_path must point to an existing directory on the host')

        if not self.allowed_mount_roots:
            raise BoxValidationError('host_path mounting is disabled because no allowed_mount_roots are configured')

        for allowed_root in self.allowed_mount_roots:
            if _is_path_under(host_path, allowed_root):
                return

        allowed_roots = ', '.join(self.allowed_mount_roots)
        raise BoxValidationError(f'host_path is outside allowed_mount_roots: {allowed_roots}')

    def _load_profile(self) -> BoxProfile:
        profile_name = str(self._local_config().get('profile', 'default')).strip() or 'default'

        profile = BUILTIN_PROFILES.get(profile_name)
        if profile is None:
            available = ', '.join(sorted(BUILTIN_PROFILES))
            raise BoxValidationError(f"unknown box profile '{profile_name}', available profiles: {available}")
        return profile

    def _apply_profile(self, params: dict):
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

        if normalized_timeout > profile.max_timeout_sec:
            params['timeout_sec'] = profile.max_timeout_sec

    def _max_workspace_entries(self) -> int:
        data = getattr(getattr(self.ap, 'instance_config', None), 'data', {})
        try:
            configured = int(
                data.get('box', {}).get('limits', {}).get('max_workspace_entries', _DEFAULT_MAX_WORKSPACE_ENTRIES)
            )
        except (AttributeError, TypeError, ValueError):
            configured = _DEFAULT_MAX_WORKSPACE_ENTRIES
        return min(max(configured, 1), _HARD_MAX_WORKSPACE_ENTRIES)

    @staticmethod
    def _get_workspace_usage(
        root: str,
        *,
        stop_after_bytes: int,
        max_entries: int,
    ) -> tuple[int, int, bool]:
        """Scan depth-first without recursion and stop at either hard bound."""

        total = 0
        entries_seen = 0
        directories = [root]
        while directories:
            path = directories.pop()
            try:
                with os.scandir(path) as entries:
                    for entry in entries:
                        entries_seen += 1
                        if entries_seen > max_entries:
                            return total, entries_seen, True
                        try:
                            if entry.is_symlink():
                                total += entry.stat(follow_symlinks=False).st_size
                            elif entry.is_dir(follow_symlinks=False):
                                directories.append(entry.path)
                            else:
                                total += entry.stat(follow_symlinks=False).st_size
                        except FileNotFoundError:
                            continue
                        if total > stop_after_bytes:
                            return total, entries_seen, False
            except FileNotFoundError:
                continue
        return total, entries_seen, False

    async def _enforce_workspace_quota(self, spec: BoxSpec, *, phase: str) -> None:
        if spec.host_path is None or spec.workspace_quota_mb <= 0:
            return

        host_path = os.path.realpath(spec.host_path)
        if not os.path.isdir(host_path):
            return

        # Walk the workspace off the event loop — this runs on every
        # quota-enforced exec, and a large tree would otherwise block the whole
        # asyncio runtime (all bots/pipelines) for the duration of the scan.
        limit_bytes = spec.workspace_quota_mb * _MIB
        max_entries = self._max_workspace_entries()
        used_bytes, entries_seen, entry_limit_exceeded = await asyncio.to_thread(
            self._get_workspace_usage,
            host_path,
            stop_after_bytes=limit_bytes,
            max_entries=max_entries,
        )
        if entry_limit_exceeded:
            raise BoxValidationError(
                f'workspace entry limit exceeded {phase}: '
                f'entries>{max_entries} host_path={host_path} session_id={spec.session_id}'
            )
        if used_bytes <= limit_bytes:
            return

        raise BoxValidationError(
            f'workspace quota exceeded {phase}: '
            f'used={used_bytes} bytes limit={limit_bytes} bytes '
            f'entries={entries_seen} host_path={host_path} session_id={spec.session_id}'
        )

    async def _cleanup_exceeded_session(self, context: TenantContext, spec: BoxSpec) -> None:
        try:
            await self.client.delete_session(
                spec.session_id,
                action_context=self._action_context(context),
            )
        except Exception as exc:
            self.ap.logger.warning(
                'Failed to clean up Box session after workspace quota was exceeded: '
                f'session_id={spec.session_id} error={exc}'
            )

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
        return selected == 'docker'

    async def get_backend_status(self) -> dict:
        """Return instance-level backend readiness without tenant resource data."""

        if not self._available:
            return {'available': False, 'enabled': self._enabled, 'connector_error': self._connector_error}
        backend = await self.client.get_backend_info()
        self._sync_runtime_backend_info(backend)
        return {'available': bool(backend.get('available', False)), 'enabled': self._enabled, 'backend': backend}

    async def get_status(self, context: TenantContext) -> dict:
        timing_started = time.perf_counter()
        execution_context = await self._validated_execution_context(context)
        if self._cloud_managed and self._available:
            await self._require_validated_workspace_sandbox(execution_context)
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
        runtime_rpc_started = time.perf_counter()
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
        self._sync_runtime_backend_info(backend_info)
        from .settings import get_settings

        settings_started = time.perf_counter()
        saved = await get_settings(self.ap, execution_context.workspace_uuid)
        settings_uow_ms = (time.perf_counter() - settings_started) * 1000
        selected = saved.get('backend')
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
        workspace_cap = values.get('max_sessions') or (_get_box_config(self.ap).get('workspace_limit_caps') or {}).get(
            'max_sessions'
        )
        if workspace_cap and capacity:
            limit = min(workspace_cap, capacity.get('limit', workspace_cap))
            runtime_status = {
                **runtime_status,
                'capacity': {**capacity, 'limit': limit, 'remaining': max(0, limit - capacity.get('used', 0))},
            }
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
                    'No supported sandbox backend (Docker / nsjail / E2B) is available. '
                    'Trusted local development may explicitly select the unsafe host backend.'
                )
        self.ap.logger.info(
            'box_status_timing '
            f'workspace_uuid={execution_context.workspace_uuid} '
            f'mode={self.file_transfer_mode} selected_backend={selected or "default"} '
            f'probe_mode={probe_mode} '
            f'placement_ms={placement_ms:.3f} runtime_rpc_ms={runtime_rpc_ms:.3f} '
            f'settings_uow_ms={settings_uow_ms:.3f} probe_ms={probe_ms:.3f} '
            f'post_placement_ms={post_placement_ms:.3f} '
            f'total_ms={(time.perf_counter() - timing_started) * 1000:.3f}'
        )
        return payload
