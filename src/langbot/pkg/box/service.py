from __future__ import annotations

import asyncio
import collections
import datetime as _dt
import functools
import hashlib
import json
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

import pydantic

from langbot_plugin.box.async_utils import await_shielded_deferred_cancel
from langbot_plugin.box.client import BoxRuntimeClient
from langbot_plugin.entities.io.context import ActionContext
from .admission import SandboxAdmissionController
from .backend_policy import BackendPolicy
from .billing import SandboxBilling
from ..cloud.box_policy import cloud_box_policy
from .compat import negotiated
from .config import get_box_config
from . import transfers
from .artifacts import BoxArtifactCoordinator
from .binding_recovery import BoxBindingRecoveryCoordinator
from .connection import BoxConnectionCoordinator
from .connector import BoxRuntimeConnector
from .policy import BoxPolicyManager, WorkspaceSandboxSelection
from .transfers import BoxTransferCoordinator
from .usage_reporting import BoxUsageReporterCoordinator
from ..telemetry import features as telemetry_features
from ..utils import perf
from ..api.http.context import ExecutionContext
from ..api.http.service.tenant import TenantContext, require_workspace_uuid
from ..entity.shared_sandbox import SharedSandbox
from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxError,
    BoxExecutionOutcomeUnknownError,
    BoxQueueFullError,
    BoxQueueTimeoutError,
    BoxRuntimeUnavailableError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxValidationError,
)
from langbot_plugin.box.models import (
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxManagedProcessInfo,
    BoxManagedProcessSpec,
    BoxProfile,
    BoxSpec,
    SandboxAdmissionGrant,
)

from .managed_turn import ManagedBoxTurn, turn_lease_options

_INT_ADAPTER = pydantic.TypeAdapter(int)
_UTC = _dt.timezone.utc
_MAX_RECENT_ERRORS = 50
_MIB = 1024 * 1024

if TYPE_CHECKING:
    from langbot_plugin.box.models import E2BConnectionConfig

    from ..core import app as core_app
    import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query


def _connection_for(box: BoxService) -> BoxConnectionCoordinator:
    coordinator = getattr(box, '_connection', None)
    return coordinator if isinstance(coordinator, BoxConnectionCoordinator) else BoxConnectionCoordinator(box)


def _usage_for(box: BoxService) -> BoxUsageReporterCoordinator:
    coordinator = getattr(box, '_usage', None)
    return coordinator if isinstance(coordinator, BoxUsageReporterCoordinator) else BoxUsageReporterCoordinator(box)


def _artifacts_for(box: BoxService) -> BoxArtifactCoordinator:
    coordinator = getattr(box, '_artifacts', None)
    return coordinator if isinstance(coordinator, BoxArtifactCoordinator) else BoxArtifactCoordinator(box)


def _recovery_for(box: BoxService) -> BoxBindingRecoveryCoordinator:
    coordinator = getattr(box, '_recovery', None)
    return coordinator if isinstance(coordinator, BoxBindingRecoveryCoordinator) else BoxBindingRecoveryCoordinator(box)


def _transfers_for(box: BoxService) -> BoxTransferCoordinator:
    coordinator = getattr(box, '_transfers', None)
    return coordinator if isinstance(coordinator, BoxTransferCoordinator) else BoxTransferCoordinator(box)


def _policy_for(box: BoxService) -> BoxPolicyManager:
    coordinator = getattr(box, '_policy', None)
    return coordinator if isinstance(coordinator, BoxPolicyManager) else BoxPolicyManager(box)


class BoxService:
    def __init__(
        self,
        ap: core_app.Application,
        client: BoxRuntimeClient | None = None,
        output_limit_chars: int = 4000,
    ):
        self.ap = ap
        self._connection = BoxConnectionCoordinator(self)
        self._usage = BoxUsageReporterCoordinator(self)
        self._artifacts = BoxArtifactCoordinator(self)
        self._recovery = BoxBindingRecoveryCoordinator(self)
        self._transfers = BoxTransferCoordinator(self)
        self._policy = BoxPolicyManager(self)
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
        return await _connection_for(self).initialize()

    async def _abort_failed_cloud_initialization(self) -> None:
        return await _connection_for(self).abort_failed_cloud_initialization()

    async def _on_runtime_disconnect(self, connector: BoxRuntimeConnector) -> None:
        return await _connection_for(self).on_runtime_disconnect(connector)

    async def _reconnect_loop(self, connector: BoxRuntimeConnector) -> None:
        return await _connection_for(self).reconnect_loop(connector)

    async def _verify_cloud_runtime(self) -> None:
        return await _connection_for(self).verify_cloud_runtime()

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
        return await _usage_for(self).flush_cloud_sandbox_usage()

    async def _usage_report_loop(self) -> None:
        return await _usage_for(self).usage_report_loop()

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
        return await _artifacts_for(self).prepare_skill_artifact(context, name, revision, skip_probe=skip_probe)

    async def prepare_execution_artifacts(
        self,
        query,
        context: TenantContext | None = None,
        *,
        on_cache_miss: bool = False,
    ) -> list[dict]:
        return await _artifacts_for(self).prepare_execution_artifacts(query, context, on_cache_miss=on_cache_miss)

    async def cleanup_run_files(self, query) -> None:
        return await _artifacts_for(self).cleanup_run_files(query)

    def _managed_policy_payload(
        self,
        context: TenantContext,
        spec_payload: dict,
        *,
        trusted_artifact_mounts: list[dict] | None = None,
        workspace_credentials: bool = False,
        managed_assistant: bool = False,
    ) -> dict:
        return _policy_for(self).managed_policy_payload(
            context,
            spec_payload,
            trusted_artifact_mounts=trusted_artifact_mounts,
            workspace_credentials=workspace_credentials,
            managed_assistant=managed_assistant,
        )

    def _reject_cloud_managed_process(self) -> None:
        if self._cloud_managed:
            raise BoxAdmissionError('Managed processes are disabled for Cloud sandboxes')

    async def _recover_timed_out_binding(
        self, query: pipeline_query.Query, binding, *, retired_generation: str | None = None
    ) -> None:
        return await _recovery_for(self).recover_timed_out_binding(
            query, binding, retired_generation=retired_generation
        )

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
        allow_timeout_recovery: bool = True,
        expected_session_generation: str | None = None,
        file_operation: bool = False,
    ) -> BoxExecutionResult:
        """Execute within the bound Workspace and preserve the raw result for file transfers."""
        timing_started = time.perf_counter()
        from .binding import BoxRunGuard

        run = BoxRunGuard(self, query)
        binding = run.binding
        if spec_payload.get('session_id') not in (None, '', run.session_id):
            raise BoxValidationError('session_id must match the bound Box')
        if (
            allow_timeout_recovery
            and (binding.timed_out_reset or binding.pending_inputs)
            and binding.session_generation is not None
        ):
            await self._recover_timed_out_binding(query, binding)
            run.check()
        if not self._available:
            raise BoxError(
                'Box runtime is not available. Configure an available Box backend before using Box features.'
            )
        generation = (
            expected_session_generation if expected_session_generation is not None else binding.session_generation
        )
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
            execution_context = await self._validated_execution_context(run.context)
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
        run.check()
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
        action_context = self._action_context(execution_context)

        async def execute_once():
            nonlocal artifact_cache_miss, artifact_prepare_ms
            run.check()
            # Mark before sending: even a lost RPC reply can leave files behind.
            binding.needs_file_cleanup = True
            execute = self.client.execute
            if file_operation and negotiated(self.client, 'structured_file_operation', 'execute_file_operation'):
                execute = self.client.execute_file_operation
            try:
                with perf.span('box.client', run_id=binding.run_id):
                    return await execute(
                        spec,
                        action_context=action_context,
                    )
            except BoxError as exc:
                if not artifact_mounts:
                    raise
                from langbot_plugin.box.errors import BoxArtifactNotPreparedError

                if not isinstance(exc, BoxArtifactNotPreparedError):
                    raise
                run.check()
                artifact_cache_miss = True
                artifact_prepare_started = time.perf_counter()
                with perf.span('box.artifacts', run_id=binding.run_id):
                    await self.prepare_execution_artifacts(query, execution_context, on_cache_miss=True)
                artifact_prepare_ms = (time.perf_counter() - artifact_prepare_started) * 1000
                run.check()
                with perf.span('box.client', run_id=binding.run_id, operation='retry'):
                    return await execute(spec, action_context=action_context)

        try:
            try:
                result = await execute_once()
            except BoxSessionRetiredByTimeoutError as exc:
                if not allow_timeout_recovery:
                    raise
                # Only this pre-execution rejection is safe to retry, and only once.
                if (
                    not generation
                    or exc.retired_generation != generation
                    or not binding.session_generation
                    or (
                        binding.session_generation != generation
                        and not binding.is_timeout_recovery_ancestor(generation, binding.session_generation)
                    )
                ):
                    raise
                run.check()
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
                try:
                    run.check()
                except BoxValidationError as exc:
                    raise BoxExecutionOutcomeUnknownError(
                        'Box execution finished after the run changed. Do not replay the command.'
                    ) from exc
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

    async def execute_file_operation(self, command: str, query: pipeline_query.Query) -> dict:
        """File tools exchange a bounded JSON record, never an exec preview."""
        result = await self._execute_spec_payload_result(
            {'cmd': command, 'timeout_sec': 30}, query, file_operation=True
        )
        if not result.ok:
            failure = self._serialize_result(result)
            return {
                'ok': False,
                'error': failure['stderr'] or failure['stdout'] or 'Box execution failed',
                'status': failure['status'],
                'exit_code': failure['exit_code'],
            }
        record = getattr(result, 'file_result', None)
        if record is None:
            # Legacy Runtime. Parse the complete record before display limits.
            try:
                if len(result.stdout) <= 1_048_576:
                    record = json.loads(result.stdout.rstrip().rsplit('\n', 1)[-1])
            except (ValueError, RecursionError):
                pass
        if not isinstance(record, dict) or type(record.get('ok')) is not bool:
            return {'ok': False, 'error': 'Invalid or incomplete Box file result'}
        return record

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
                if not negotiated(self.client, 'conditional_session_delete', 'delete_session_generation'):
                    # A GET followed by an unconditional DELETE races a replacement.
                    # Legacy sessions keep their normal idle expiry.
                    self.ap.logger.warning('Workflow Box cleanup deferred: Runtime lacks conditional session deletion')
                    return
                await self.client.delete_session_generation(
                    session_id, expected_generation, action_context=action_context
                )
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
                session = await self.client.create_session(
                    spec.model_copy(update={'cmd': '', 'env': {}}), action_context=action_context
                )
                receipt = shared_sandbox.pin(session)
            if receipt[0] != spec.session_id:
                raise BoxSessionNotFoundError('The shared sandbox configuration changed. Restart the task.')
            spec = spec.model_copy(update={'expected_session_generation': receipt[1]})
        if on_session_resolved is not None:
            on_session_resolved(spec.session_id)
        managed_turn = None
        try:
            if (
                selected.backend == 'e2b'
                and self.managed_admission_required
                and not spec.expected_session_generation
                and all(
                    callable(getattr(self.client, method, None))
                    for method in ('create_session', 'retain_managed_turn', 'finish_managed_turn')
                )
            ):
                managed_turn = ManagedBoxTurn(f'internal-{uuid.uuid4().hex}', action_context)
                acquired = await managed_turn.acquire(
                    self.client,
                    lambda token: self.client.create_session(
                        spec.model_copy(update={'cmd': '', 'env': {}, 'managed_turn_id': token}),
                        action_context=action_context,
                        **turn_lease_options(self.client),
                    ),
                )
                if isinstance(acquired, dict):
                    generation = acquired.get('session_generation')
                    if isinstance(generation, str) and generation:
                        spec = spec.model_copy(update={'expected_session_generation': generation})
            result = await self.client.execute(spec, action_context=action_context)
        finally:
            if managed_turn is not None:
                await await_shielded_deferred_cancel(managed_turn.finish(self.client))
            if ephemeral and not self._cloud_managed:
                deferred_cancel = await self._cleanup_ephemeral_session(
                    spec.session_id, action_context, require_confirmation=require_cleanup
                )
                if deferred_cancel is not None:
                    raise deferred_cancel
        try:
            await self._validated_execution_context(execution_context)
        except Exception as exc:
            raise BoxExecutionOutcomeUnknownError(
                f'Box execution finished but workspace validation failed: {exc}'
            ) from exc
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
    _ATTACHMENT_MAX_BYTES = transfers.ATTACHMENT_MAX_BYTES
    _ATTACHMENT_MAX_FILES = transfers.ATTACHMENT_MAX_FILES
    _ATTACHMENT_MAX_TOTAL_BYTES = transfers.ATTACHMENT_MAX_TOTAL_BYTES
    ATTACHMENT_MAX_BYTES = transfers.AttachmentLimit()
    ATTACHMENT_MAX_FILES = transfers.AttachmentLimit()
    ATTACHMENT_MAX_TOTAL_BYTES = transfers.AttachmentLimit()

    def _attachment_query_key(self, query: pipeline_query.Query) -> str:
        return _transfers_for(self).attachment_query_key(query)

    @staticmethod
    def _sanitize_attachment_name(name: str, fallback: str) -> str:
        return BoxTransferCoordinator.sanitize_attachment_name(name, fallback)

    @classmethod
    async def _component_to_bytes(cls, component, adapter=None) -> tuple[bytes, str] | None:
        return await BoxTransferCoordinator.component_to_bytes(component, adapter, max_bytes=cls._ATTACHMENT_MAX_BYTES)

    async def _write_files_into_sandbox(
        self,
        query: pipeline_query.Query,
        subdir: str,
        target_mount_dir: str,
        files: list[tuple[str, bytes]],
    ) -> list[str]:
        return await _transfers_for(self).write_files_into_sandbox(query, subdir, target_mount_dir, files)

    async def _write_files_network(self, query, target_dir, files):
        return await _transfers_for(self).write_files_network(query, target_dir, files)

    async def _execute_file_script(
        self,
        query,
        script,
        *,
        prepare_artifacts: bool = True,
        allow_timeout_recovery: bool = True,
        expected_session_generation: str | None = None,
    ):
        return await _transfers_for(self).execute_file_script(
            query,
            script,
            prepare_artifacts=prepare_artifacts,
            allow_timeout_recovery=allow_timeout_recovery,
            expected_session_generation=expected_session_generation,
        )

    async def _cleanup_network_script(self, query, script, subject, *, expected_session_generation: str | None = None):
        return await _transfers_for(self).cleanup_network_script(
            query, script, subject, expected_session_generation=expected_session_generation
        )

    async def _file_metadata(
        self,
        query,
        script,
        paths=None,
        *,
        allow_timeout_recovery: bool = True,
        expected_session_generation: str | None = None,
    ):
        return await _transfers_for(self).file_metadata(
            query,
            script,
            paths,
            allow_timeout_recovery=allow_timeout_recovery,
            expected_session_generation=expected_session_generation,
        )

    async def _read_selected_files_network(self, query, paths):
        return await _transfers_for(self).read_selected_files_network(query, paths)

    async def export_skill_draft(self, query, sandbox_path: str) -> bytes:
        return await _transfers_for(self).export_skill_draft(query, sandbox_path)

    async def materialize_inbound_attachments(
        self, query: pipeline_query.Query, *, resolved: tuple[object, bytes] | None = None
    ) -> list[dict]:
        return await _transfers_for(self).materialize_inbound_attachments(query, resolved=resolved)

    async def collect_selected_files(self, query, paths):
        return await _transfers_for(self).collect_selected_files(query, paths)

    async def clear_selected_files(self, query, items):
        return await _transfers_for(self).clear_selected_files(query, items)

    @staticmethod
    def _classify_outbound_entries(entries: list[dict], *, include_source_path: bool = False) -> list[dict]:
        return BoxTransferCoordinator.classify_outbound_entries(entries, include_source_path=include_source_path)

    async def shutdown(self):
        return await _connection_for(self).shutdown()

    def dispose(self):
        return _connection_for(self).dispose()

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
        return _policy_for(self).build_spec(spec_payload, max_timeout_sec=max_timeout_sec)

    async def resolve_workspace_selection(self, context: TenantContext) -> WorkspaceSandboxSelection:
        return await _policy_for(self).resolve_workspace_selection(context)

    def _requires_platform_choice(self, backend, saved: dict) -> bool:
        # A deployment switch must not silently turn a Workspace's own
        # provider account into a charge against the Workspace owner.
        return _policy_for(self).requires_platform_choice(backend, saved)

    def _saved_selection(self, backend, saved: dict) -> WorkspaceSandboxSelection:
        return _policy_for(self).saved_selection(backend, saved)

    def _selection(self, backend, e2b, limits) -> WorkspaceSandboxSelection:
        return _policy_for(self).selection(backend, e2b, limits)

    async def _execution_selection(self, context, backend, e2b, limits) -> WorkspaceSandboxSelection:
        # Cloud must admit and execute using the current server-owned settings.
        return await _policy_for(self).execution_selection(context, backend, e2b, limits)

    async def resolve_workspace_backend(self, context: TenantContext) -> str | None:
        return await _policy_for(self).resolve_workspace_backend(context)

    def _deployment_e2b_config(self) -> dict:
        return _policy_for(self).deployment_e2b_config()

    @property
    def allows_workspace_e2b(self) -> bool:
        return _policy_for(self).allows_workspace_e2b

    def _uses_workspace_e2b(self, saved: dict) -> bool:
        return _policy_for(self).uses_workspace_e2b(saved)

    @staticmethod
    def _reject_disallowed_cloud_e2b_endpoint(url: str) -> None:
        return BoxPolicyManager.reject_disallowed_cloud_e2b_endpoint(url)

    async def _prepare_e2b_config(self, context: TenantContext, draft: dict) -> E2BConnectionConfig:
        return await _policy_for(self).prepare_e2b_config(context, draft)

    def _validate_workspace_e2b(self, config: dict) -> E2BConnectionConfig:
        return _policy_for(self).validate_workspace_e2b(config)

    def configured_workspace_limit_defaults(self) -> dict:
        return _policy_for(self).configured_workspace_limit_defaults()

    def workspace_limit_caps(self) -> dict:
        return _policy_for(self).workspace_limit_caps()

    def workspace_limit_defaults(self, *, session_ttl_sec: int | None = None) -> dict:
        return _policy_for(self).workspace_limit_defaults(session_ttl_sec=session_ttl_sec)

    def _limit_capabilities(self, item: dict) -> dict:
        return _policy_for(self).limit_capabilities(item)

    def _prepare_limits(self, limits: dict, backend: str, settings: dict) -> dict:
        return _policy_for(self).prepare_limits(limits, backend, settings)

    async def _sync_runtime_max_sessions(self, desired_max_sessions: int | None) -> None:
        return await _connection_for(self).sync_runtime_max_sessions(desired_max_sessions)

    @staticmethod
    def _apply_workspace_limits(payload: dict, entry: dict) -> dict:
        return BoxPolicyManager.apply_workspace_limits(payload, entry)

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
        return _policy_for(self).check_backend_profile(item)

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
        return await _policy_for(self).get_workspace_backend_settings(
            context,
            refresh=refresh,
            e2b_draft=e2b_draft,
            e2b_model=e2b_model,
            e2b_source=e2b_source,
            validate_e2b_template=validate_e2b_template,
        )

    async def test_workspace_backend(self, context: TenantContext, backend: str) -> dict:
        return await _policy_for(self).test_workspace_backend(context, backend)

    async def set_workspace_backend(
        self,
        context: TenantContext,
        backend: str,
        *,
        e2b_draft: dict | None = None,
        e2b_source: Literal['platform', 'workspace'] | None = None,
        limits: dict | None = None,
    ) -> dict:
        return await _policy_for(self).set_workspace_backend(
            context, backend, e2b_draft=e2b_draft, e2b_source=e2b_source, limits=limits
        )

    async def reset_workspace_backend(self, context: TenantContext) -> dict:
        return await _policy_for(self).reset_workspace_backend(context)

    def workspace_backend_payload(self, payload: dict, selection: WorkspaceSandboxSelection) -> dict:
        return _policy_for(self).workspace_backend_payload(payload, selection)

    def _workspace_backend_payload(self, payload: dict, selection: WorkspaceSandboxSelection) -> dict:
        return _policy_for(self).workspace_backend_payload(payload, selection)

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
            return await self.client.create_session(
                spec,
                action_context=self._action_context(execution_context),
                **(turn_lease_options(self.client) if getattr(spec, 'managed_turn_id', None) else {}),
            )
        except (BoxQueueFullError, BoxQueueTimeoutError) as exc:
            from ..i18n import t

            raise type(exc)(t('Sandbox is busy; try again later.')) from exc

    @property
    def supports_managed_process_generation(self) -> bool:
        caps = getattr(self.client, 'capabilities', ())
        return (
            getattr(self.client, 'supports_managed_process_generation', False) is True
            and isinstance(caps, (set, frozenset))
            and 'managed_process_generation' in caps
        )

    @property
    def supports_managed_process_receipt(self) -> bool:
        return (
            self.supports_managed_process_generation
            and getattr(self.client, 'supports_managed_process_receipt', False) is True
            and 'managed_process_receipt' in self.client.capabilities
        )

    def _process_guard(
        self, generation: str | None, process: str | None = None, *, require_process_absent: bool = False
    ) -> dict[str, str | bool]:
        options: dict[str, str | bool] = {}
        if process is not None or require_process_absent:
            if not generation or not self.supports_managed_process_receipt:
                raise BoxValidationError('The Box Runtime cannot verify the managed process receipt')
            if process is not None:
                options['expected_process_generation'] = process
            if require_process_absent:
                options['require_process_absent'] = True
        if generation is not None:
            if not self.supports_managed_process_generation:
                raise BoxValidationError('The Box Runtime cannot verify the managed process session generation')
            options['expected_session_generation'] = generation
        return options

    async def start_managed_process(
        self,
        context: TenantContext,
        session_id: str,
        process_payload: dict,
        *,
        expected_session_generation: str | None = None,
        require_process_absent: bool = False,
    ) -> BoxManagedProcessInfo:
        self._reject_cloud_managed_process()
        execution_context = await self._validated_execution_context(context)
        process_spec = BoxManagedProcessSpec.model_validate(process_payload)
        return await self.client.start_managed_process(
            session_id,
            process_spec,
            action_context=self._action_context(execution_context),
            **self._process_guard(expected_session_generation, require_process_absent=require_process_absent),
        )

    async def get_managed_process(
        self,
        context: TenantContext,
        session_id: str,
        process_id: str = 'default',
        *,
        expected_session_generation: str | None = None,
        expected_process_generation: str | None = None,
    ) -> BoxManagedProcessInfo:
        self._reject_cloud_managed_process()
        execution_context = await self._validated_execution_context(context)
        return await self.client.get_managed_process(
            session_id,
            process_id,
            action_context=self._action_context(execution_context),
            **self._process_guard(expected_session_generation, expected_process_generation),
        )

    async def stop_managed_process(
        self,
        context: TenantContext,
        session_id: str,
        process_id: str = 'default',
        *,
        expected_session_generation: str | None = None,
        expected_process_generation: str | None = None,
    ) -> None:
        self._reject_cloud_managed_process()
        execution_context = await self._validated_execution_context(context)
        return await self.client.stop_managed_process(
            session_id,
            process_id,
            action_context=self._action_context(execution_context),
            **self._process_guard(expected_session_generation, expected_process_generation),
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
        *,
        expected_session_generation: str | None = None,
        expected_process_generation: str | None = None,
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
        headers = self._runtime_connector.get_relay_headers(action_context)
        self._process_guard(expected_session_generation, expected_process_generation)
        if expected_session_generation is not None:
            from langbot_plugin.box.security import BOX_SESSION_GENERATION_HEADER

            headers = {**headers, BOX_SESSION_GENERATION_HEADER: expected_session_generation}
        if expected_process_generation is not None:
            from langbot_plugin.box.security import BOX_PROCESS_GENERATION_HEADER

            headers[BOX_PROCESS_GENERATION_HEADER] = expected_process_generation
        return (
            self._get_managed_process_websocket_url(
                execution_context,
                session_id,
                process_id,
            ),
            headers,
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
        return _policy_for(self).local_config()

    def _load_enabled(self) -> bool:
        return _policy_for(self).load_enabled()

    def _load_custom_image(self) -> str | None:
        return _policy_for(self).load_custom_image()

    def _load_workspace_quota_mb(self) -> int | None:
        return _policy_for(self).load_workspace_quota_mb()

    def _load_default_env(self) -> dict[str, str]:
        return _policy_for(self).load_default_env()

    def _load_profile(self) -> BoxProfile:
        return _policy_for(self).load_profile()

    def _apply_profile(self, params: dict, *, max_timeout_sec: int | None = None):
        return _policy_for(self).apply_profile(params, max_timeout_sec=max_timeout_sec)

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
        return _connection_for(self).sync_runtime_backend_info(backend_info)

    def _can_reuse_runtime_backend_status(self, selected: str, backend_info: object) -> bool:
        return _connection_for(self).can_reuse_runtime_backend_status(selected, backend_info)

    def runtime_readiness_url(self) -> str | None:
        return _connection_for(self).runtime_readiness_url()

    def runtime_ops_summary(self) -> dict:
        return _connection_for(self).runtime_ops_summary()

    async def get_backend_status(self) -> dict:
        return await _connection_for(self).get_backend_status()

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
            # STATUS must never raise the node budget. Runtime's remaining value
            # already includes competing workspaces and incomplete cleanups.
            limit = min(workspace_cap, capacity.get('limit', workspace_cap))
            remaining = max(0, limit - capacity.get('used', 0))
            reported = capacity.get('remaining')
            if type(reported) is int:
                remaining = min(remaining, max(0, reported))
            runtime_status = {
                **runtime_status,
                'capacity': {**capacity, 'limit': limit, 'remaining': remaining},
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
