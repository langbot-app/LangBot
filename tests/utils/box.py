"""Build a lightweight Host or run the same BoxService against a real Docker sandbox."""

from __future__ import annotations

from contextlib import asynccontextmanager
import datetime as dt
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot_plugin.api.entities.builtin.pipeline import query as pipeline_query
from langbot_plugin.box.backend import BaseSandboxBackend, DockerBackend
from langbot_plugin.box.client import BoxRuntimeClient
from langbot_plugin.box.models import (
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxManagedProcessSpec,
    BoxSessionInfo,
    BoxSpec,
)
from langbot_plugin.box.start_recovery import StartProbeResult
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.entities.io.context import ActionContext
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.box.binding import BoxScope, RunBoxBinding, SessionHandle
from langbot.pkg.box.service import BoxService

_UTC = dt.timezone.utc
BOX_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)
BOX_ACTION_CONTEXT = ActionContext(
    instance_uuid=BOX_CONTEXT.instance_uuid,
    workspace_uuid=BOX_CONTEXT.workspace_uuid,
    placement_generation=BOX_CONTEXT.placement_generation,
)


class InProcessBoxRuntimeClient(BoxRuntimeClient):
    """Test-only client that wraps a BoxRuntime in-process (no HTTP)."""

    capabilities = frozenset({'conditional_session_delete'})

    async def delete_session_generation(self, session_id, generation, *, action_context):
        await self._runtime.delete_session(
            self._physical_session_id(session_id, action_context),
            expected_session_generation=generation,
        )

    def __init__(self, logger, runtime=None, *, namespace_sessions: bool = False):
        self._runtime = runtime or BoxRuntime(logger=logger)
        self._namespace_sessions = namespace_sessions

    def _physical_session_id(self, session_id: str, action_context) -> str:
        if not self._namespace_sessions:
            return session_id
        from langbot_plugin.box.tenancy import namespace_session_id

        return namespace_session_id(action_context or BOX_ACTION_CONTEXT, session_id)

    def _logical_session_dict(self, item: dict | None, action_context) -> dict | None:
        if item is None or not self._namespace_sessions:
            return item
        from langbot_plugin.box.tenancy import logical_session_id

        ctx = action_context or BOX_ACTION_CONTEXT
        return {**item, 'session_id': logical_session_id(ctx, item['session_id'])}

    async def initialize(self):
        await self._runtime.initialize()

    async def execute(self, spec, *, action_context=None):
        ctx = action_context or BOX_ACTION_CONTEXT
        if self._namespace_sessions:
            spec = spec.model_copy(update={'session_id': self._physical_session_id(spec.session_id, ctx)})
        result = await self._runtime.execute(spec, action_context=ctx)
        if self._namespace_sessions:
            from langbot_plugin.box.tenancy import logical_session_id

            result = result.model_copy(update={'session_id': logical_session_id(ctx, result.session_id)})
        return result

    async def execute_file_operation(self, spec, request, *, action_context=None):
        from langbot_plugin.box.file_rpc import operation_result

        ctx = action_context or BOX_ACTION_CONTEXT
        logical_id = spec.session_id
        if self._namespace_sessions:
            spec = spec.model_copy(update={'session_id': self._physical_session_id(logical_id, ctx)})
        result = await self._runtime.execute_file_operation(spec, request, action_context=ctx)
        return operation_result(request, result).model_copy(update={'session_id': logical_id})

    async def shutdown(self):
        await self._runtime.shutdown()

    async def get_status(self, *, action_context=None):
        return await self._runtime.get_status()

    async def get_sessions(self, *, action_context=None):
        if self._namespace_sessions:
            ctx = action_context or BOX_ACTION_CONTEXT
            return [self._logical_session_dict(item, ctx) for item in self._runtime.get_sessions_for_workspace(ctx)]
        return self._runtime.get_sessions()

    async def get_backend_info(self):
        return await self._runtime.get_backend_info()

    async def delete_session(self, session_id, *, action_context=None):
        await self._runtime.delete_session(self._physical_session_id(session_id, action_context))

    async def create_session(self, spec, *, action_context=None):
        ctx = action_context or BOX_ACTION_CONTEXT
        if self._namespace_sessions:
            spec = spec.model_copy(update={'session_id': self._physical_session_id(spec.session_id, ctx)})
        created = await self._runtime.create_session(spec, action_context=ctx)
        return self._logical_session_dict(created, ctx)

    async def finish_managed_turn(self, session_id, generation, turn_id, action_context=None):
        return await self._runtime.finish_managed_turn(
            self._physical_session_id(session_id, action_context), generation, turn_id, action_context
        )

    async def upload_file(
        self,
        session_id: str,
        path: str,
        content: bytes,
        *,
        action_context=None,
        expected_session_generation: str | None = None,
    ) -> None:
        ctx = action_context or BOX_ACTION_CONTEXT
        await self._runtime.upload_file(
            self._physical_session_id(session_id, ctx),
            path,
            content,
            ctx,
            expected_session_generation=expected_session_generation,
        )

    async def download_file(
        self,
        session_id: str,
        path: str,
        *,
        action_context=None,
        directory_archive: bool = False,
        expected_session_generation: str | None = None,
    ) -> bytes:
        ctx = action_context or BOX_ACTION_CONTEXT
        return await self._runtime.download_file(
            self._physical_session_id(session_id, ctx),
            path,
            ctx,
            directory_archive=directory_archive,
            expected_session_generation=expected_session_generation,
        )

    async def prepare_artifact(self, descriptor, content: bytes | None, *, action_context=None) -> dict:
        return await self._runtime.prepare_artifact(descriptor, content, action_context or BOX_ACTION_CONTEXT)

    async def cleanup_run_files(
        self,
        session_id: str,
        io_scope: str,
        *,
        action_context=None,
        expected_session_generation: str | None = None,
    ) -> None:
        ctx = action_context or BOX_ACTION_CONTEXT
        await self._runtime.cleanup_run_files(
            self._physical_session_id(session_id, ctx),
            io_scope,
            ctx,
            expected_session_generation=expected_session_generation,
        )

    async def start_managed_process(
        self,
        session_id: str,
        spec: BoxManagedProcessSpec,
        *,
        action_context=None,
    ):
        return await self._runtime.start_managed_process(self._physical_session_id(session_id, action_context), spec)

    async def get_managed_process(
        self,
        session_id: str,
        process_id: str = 'default',
        *,
        action_context=None,
    ):
        return self._runtime.get_managed_process(self._physical_session_id(session_id, action_context), process_id)

    async def stop_managed_process(
        self,
        session_id: str,
        process_id: str = 'default',
        *,
        action_context=None,
    ):
        await self._runtime.stop_managed_process(self._physical_session_id(session_id, action_context), process_id)

    async def get_session(self, session_id: str, *, action_context=None):
        ctx = action_context or BOX_ACTION_CONTEXT
        return self._logical_session_dict(
            self._runtime.get_session(self._physical_session_id(session_id, ctx)),
            ctx,
        )

    async def init(self, config: dict) -> None:
        self._runtime.init(config)


class FakeBackend(BaseSandboxBackend):
    def __init__(self, logger: Mock, available: bool = True):
        super().__init__(logger)
        self.name = 'fake'
        self.available = available
        self.start_calls: list[str] = []
        self.start_specs: list[BoxSpec] = []
        self.exec_calls: list[tuple[str, str]] = []
        self.stop_calls: list[str] = []

    probe_result = StartProbeResult.UNKNOWN

    async def probe_failed_start(self, attempt):
        return self.probe_result

    async def is_available(self) -> bool:
        return self.available

    async def start_session(self, spec: BoxSpec) -> BoxSessionInfo:
        self.start_calls.append(spec.session_id)
        self.start_specs.append(spec)
        now = dt.datetime.now(_UTC)
        return BoxSessionInfo(
            session_id=spec.session_id,
            backend_name=self.name,
            backend_session_id=f'backend-{spec.session_id}',
            image=spec.image,
            network=spec.network,
            host_path=spec.host_path,
            host_path_mode=spec.host_path_mode,
            mount_path=spec.mount_path,
            cpus=spec.cpus,
            memory_mb=spec.memory_mb,
            pids_limit=spec.pids_limit,
            read_only_rootfs=spec.read_only_rootfs,
            created_at=now,
            last_used_at=now,
        )

    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        self.exec_calls.append((session.session_id, spec.cmd))
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=self.name,
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout=f'executed: {spec.cmd}',
            stderr='',
            duration_ms=12,
        )

    async def stop_session(self, session: BoxSessionInfo):
        self.stop_calls.append(session.session_id)


def make_selected_file(path: str, content: bytes) -> dict:
    """Simulate a verified download in tests that replace the Box transfer."""
    from langbot.pkg.box.transfers import _outbound_entry

    return _outbound_entry('/workspace/' + path, content, hashlib.sha256(content).hexdigest(), 'generation', 'run')


def make_binding(run_id, session_id, spec, io_scope, *, session_generation=None, **kwargs):
    """An unpinned generation is only used by tests exercising implicit creation."""
    scope = BoxScope.for_run(BOX_CONTEXT, None, None)
    handle = SessionHandle(scope, session_id, session_generation, None, None)
    return RunBoxBinding(run_id, handle, spec, io_scope, **kwargs)


def bind_run(state, binding):
    """Mirror the registry established by RunnerBoxService.bind in tests that omit acquisition."""
    from langbot.pkg.agent.runner.output_files import outputs_for

    outputs_for(state, run_id=binding.run_id, create=True)
    state.ensure_box().binding = binding
    return state


def make_query(query_id: int = 42, *, bound: bool = True) -> pipeline_query.Query:
    query = pipeline_query.Query.model_construct(
        query_id=query_id,
        query_uuid=f'query-{query_id}',
        instance_uuid=BOX_CONTEXT.instance_uuid,
        workspace_uuid=BOX_CONTEXT.workspace_uuid,
        placement_generation=BOX_CONTEXT.placement_generation,
        bot_uuid='bot-a',
        pipeline_uuid='pipeline-a',
        launcher_type='person',
        launcher_id='test_user',
        sender_id='test_user',
        variables={
            'launcher_type': 'person',
            'launcher_id': 'test_user',
            'sender_id': 'test_user',
            'query_id': str(query_id),
        },
    )

    if bound:
        bind_run(run_context(query), make_binding(f'run-{query_id}', 'person_test_user', {}, f'query-{query_id}'))
    return query


def make_app(
    logger: Mock,
    allowed_mount_roots: list[str] | None = None,
    profile: str = 'default',
    host_root: str = '',
    workspace_quota_mb: int | None = None,
    enabled: bool = True,
    force_box_session_id_template: str = '',
):
    box_config = {
        'enabled': enabled,
        'backend': 'local',
        'runtime': {'endpoint': ''},
        'local': {
            'profile': profile,
            'host_root': host_root,
            'allowed_mount_roots': allowed_mount_roots or [],
            'default_workspace': '',
        },
        'e2b': {'api_key': '', 'api_url': '', 'template': ''},
    }
    if workspace_quota_mb is not None:
        box_config['local']['workspace_quota_mb'] = workspace_quota_mb

    workspace_service = SimpleNamespace(
        instance_uuid=BOX_CONTEXT.instance_uuid,
        get_execution_binding=AsyncMock(
            return_value=SimpleNamespace(
                instance_uuid=BOX_CONTEXT.instance_uuid,
                workspace_uuid=BOX_CONTEXT.workspace_uuid,
                placement_generation=BOX_CONTEXT.placement_generation,
            )
        ),
    )
    return SimpleNamespace(
        logger=logger,
        workspace_service=workspace_service,
        instance_config=SimpleNamespace(
            data={
                'box': box_config,
                'system': {'limitation': {'force_box_session_id_template': force_box_session_id_template}},
            }
        ),
    )


class FixtureDockerBackend(DockerBackend):
    async def cleanup_orphaned_containers(self, current_instance_id=''):
        # A shared developer daemon can contain another probe's live sandboxes.
        pass


class _DockerClient(InProcessBoxRuntimeClient):
    async def shutdown(self):
        # BoxService suppresses client shutdown errors. The fixture owns and awaits this Runtime directly.
        pass

    async def get_status(self, *, action_context=None):
        return {**await self._runtime.get_status(), 'capacity': await self._runtime.get_capacity(action_context)}


@asynccontextmanager
async def docker_box(app, data_dir):
    """Real Docker execution with a private Runtime and workspace-scoped session IDs."""
    backend = FixtureDockerBackend(app.logger)
    if not await backend.is_available():
        pytest.skip('Docker is required for the real Box probe')
    runtime = BoxRuntime(logger=app.logger, backends=[backend], max_sessions=1, data_dir=data_dir)
    config = app.instance_config.data['box']
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(config, 'enabled', True)
        patch.setitem(config, 'backend', 'docker')
        patch.setitem(config, 'local', {**config.get('local', {}), 'image': 'python:3.12-alpine'})
        box = BoxService(app, client=_DockerClient(app.logger, runtime, namespace_sessions=True))
        patch.setattr(app, 'box_service', box, raising=False)
        try:
            await box.initialize()
            yield box
        finally:
            try:
                await box.shutdown()
            finally:
                await runtime.shutdown()
