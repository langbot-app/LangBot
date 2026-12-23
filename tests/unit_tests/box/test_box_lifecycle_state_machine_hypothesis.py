"""Core workspace operations against the in-tree Runtime and a local file-backed test backend."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import pytest
from hypothesis import strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from langbot_plugin.box.errors import BoxCapacityExceededError, BoxError, BoxValidationError
from langbot_plugin.box.models import BoxExecutionStatus
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.start_recovery import StartProbeResult
from langbot_plugin.box.tenancy import namespace_session_id

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.box.service import BoxService
from langbot.pkg.box.workspace import BoxWorkspaceSession
from tests.unit_tests.box.test_box_admission import _CONTEXT, _controller, _snapshot
from tests.utils.box import FakeBackend, InProcessBoxRuntimeClient, make_app


class LocalBox:
    def __init__(self, directory, capacity):
        app = make_app(Mock())
        self.backend = FakeBackend(app.logger)
        self.backend.name = 'docker'
        self.runtime = BoxRuntime(app.logger, backends=[self.backend], data_dir=directory)
        self.runtime.init({'limits': {'max_sessions': capacity}})
        self.client = InProcessBoxRuntimeClient(app.logger, self.runtime, namespace_sessions=True)
        self.service = BoxService(app, client=self.client)
        self.contexts = {
            ws: ExecutionContext(instance_uuid='instance-a', workspace_uuid=ws, placement_generation=1)
            for ws in ('a', 'b', 'c')
        }
        app.workspace_service.get_execution_binding.side_effect = lambda ws, **kw: self.contexts[ws]
        self.root = directory / 'workspaces'

    def handle(self, ws, name):
        return BoxWorkspaceSession(self.service, self.contexts[ws], name, selected_backend='docker', selected_limits={})

    def dirs(self):
        return set(self.root.glob('.langbot-network-workspaces/*/*'))


class WorkspaceLifecycle(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.temp = TemporaryDirectory()
        self.runner = asyncio.Runner()
        self.box = LocalBox(Path(self.temp.name), capacity=2)
        self.runner.run(self.box.service.initialize())
        self.live = {}
        self.files = {}

    @rule(ws=st.sampled_from(('a', 'b', 'c')), name=st.sampled_from(('shared', 'second')))
    def create(self, ws, name):
        handle = self.box.handle(ws, name)
        key = ws, name
        handle.selected_limits = {'config': {'max_sessions': 1}, 'revision': 'r1'}
        if key not in self.live and (len(self.live) == 2 or any(owner == ws for owner, _ in self.live)):
            with pytest.raises(BoxCapacityExceededError):
                self.runner.run(handle.create_session())
            return
        receipt = self.runner.run(handle.create_session())
        if key in self.live:
            assert receipt['session_generation'] == self.live[key][2]
        else:
            path = Path(self.box.backend.start_specs[-1].host_path)
            self.live[key] = handle, path, receipt['session_generation']
            self.files[key] = {}

    @precondition(lambda self: bool(self.live))
    @rule(data=st.data(), folder=st.sampled_from(('inbox', 'outbox')), content=st.binary(max_size=24))
    def stage(self, data, folder, content):
        key = data.draw(st.sampled_from(sorted(self.live)))
        handle, _, generation = self.live[key]
        filename = f'{folder}/run/shared.txt'
        self.runner.run(
            self.box.client.upload_file(
                handle.session_id,
                f'/workspace/{filename}',
                content,
                action_context=self.box.service._action_context(handle.execution_context),
                expected_session_generation=generation,
            )
        )
        self.files[key][filename] = content

    @precondition(lambda self: bool(self.live))
    @rule(data=st.data())
    def delete(self, data):
        key = data.draw(st.sampled_from(sorted(self.live)))
        handle, path, _ = self.live.pop(key)
        self.runner.run(handle.cleanup())
        assert not path.exists()
        del self.files[key]

    @invariant()
    def compare_runtime_to_model(self):
        expected_slots = {}
        paths = set()
        for key, (handle, path, _) in self.live.items():
            ctx = self.box.service._action_context(handle.execution_context)
            expected_slots.setdefault((ctx.instance_uuid, ctx.workspace_uuid), set()).add(
                namespace_session_id(ctx, handle.session_id)
            )
            paths.add(path)
            assert {
                p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob('*') if p.is_file()
            } == self.files[key]
        assert len(paths) == len(self.live) <= 2
        assert self.box.dirs() == paths
        assert self.box.runtime._workspace_reserved_sessions == expected_slots
        for ws, ctx in self.box.contexts.items():
            sessions = self.runner.run(self.box.service.get_sessions(ctx))
            assert sorted(item['session_id'] for item in sessions) == sorted(
                handle.session_id for (owner, _), (handle, _, _) in self.live.items() if owner == ws
            )

    def teardown(self):
        try:
            self.runner.run(self.box.service.shutdown())
            assert not self.box.dirs()
            assert not self.box.runtime._workspace_reserved_sessions
        finally:
            self.runner.close()
            self.temp.cleanup()


TestWorkspaceLifecycle = WorkspaceLifecycle.TestCase
TestWorkspaceLifecycle.settings = scaled_settings(max_examples=30, stateful_step_count=20, deadline=None)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['cancel', 'timeout', 'exception'])
async def test_ephemeral_execution_releases_capacity_and_files(tmp_path, outcome):
    box = LocalBox(tmp_path, capacity=1)
    await box.service.initialize()
    entered, finish = asyncio.Event(), asyncio.Event()
    normal_exec = box.backend.exec

    async def gated_exec(session, spec):
        await box.backend.upload_file(session, '/workspace/outbox/run/result', b'partial', 32)
        entered.set()
        await finish.wait()
        if outcome == 'exception':
            raise BoxError('backend execution failed')
        result = await normal_exec(session, spec)
        return result.model_copy(update={'status': BoxExecutionStatus.TIMED_OUT})

    box.backend.exec = gated_exec
    task = asyncio.create_task(
        box.service.execute_in_context(
            box.contexts['a'], {'cmd': 'work'}, selected_backend='docker', selected_limits={}, ephemeral=True
        )
    )
    replacement = box.handle('b', 'replacement')
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            with pytest.raises(BoxCapacityExceededError):
                await replacement.create_session()
            (directory,) = box.dirs()
            assert (directory / 'outbox/run/result').read_bytes() == b'partial'
            if outcome == 'cancel':
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                finish.set()
                if outcome == 'exception':
                    with pytest.raises(BoxError, match='backend execution failed'):
                        await task
                else:
                    assert (await task).status == BoxExecutionStatus.TIMED_OUT
            assert box.runtime._workspace_reserved_sessions == {}
            assert box.dirs() == set()
            await replacement.create_session()
            await replacement.cleanup()
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
        await box.service.shutdown()


@pytest.mark.asyncio
async def test_failed_atomic_upload_preserves_previous_file(tmp_path, monkeypatch):
    box = LocalBox(tmp_path, capacity=1)
    await box.service.initialize()
    handle = box.handle('a', 'shared')
    try:
        await handle.create_session()
        action = box.service._action_context(handle.execution_context)
        path = '/workspace/inbox/run/shared'
        await box.client.upload_file(handle.session_id, path, b'old', action_context=action)
        with monkeypatch.context() as patch:
            patch.setattr('os.replace', Mock(side_effect=OSError('replace failed')))
            with pytest.raises(BoxValidationError, match='replace failed'):
                await box.client.upload_file(handle.session_id, path, b'new', action_context=action)
        (directory,) = box.dirs()
        assert [p.name for p in (directory / 'inbox/run').iterdir()] == ['shared']
        assert (directory / 'inbox/run/shared').read_bytes() == b'old'
        await handle.cleanup()
        assert not box.dirs()
        assert not box.runtime._workspace_reserved_sessions
    finally:
        await box.service.shutdown()


@pytest.mark.asyncio
async def test_cancelled_grant_install_releases_waiting_revocation():
    controller, client, _ = _controller(_snapshot())
    entered, revoking = asyncio.Event(), asyncio.Event()

    async def blocked(grant):
        entered.set()
        await asyncio.Future()

    async def revoke():
        revoking.set()
        await controller.revoke(_CONTEXT)

    client.upsert_sandbox_admission_grant.side_effect = blocked
    async with asyncio.timeout(5):
        installing = asyncio.create_task(controller.require(_CONTEXT))
        await entered.wait()
        waiting = asyncio.create_task(revoke())
        await revoking.wait()
        client.revoke_sandbox_admission_grant.assert_not_awaited()
        installing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await installing
        await waiting
        client.revoke_sandbox_admission_grant.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('fail', [False, True])
async def test_raw_execution_handle_can_delete_implicitly_created_session(tmp_path, fail):
    box = LocalBox(tmp_path, capacity=1)
    await box.service.initialize()
    handle = box.handle('a', 'raw')
    try:
        if fail:

            async def fail_exec(session, spec):
                raise BoxError('failed inside the session')

            box.backend.exec = fail_exec
            with pytest.raises(BoxError, match='failed inside the session'):
                await handle.execute_raw('work')
        else:
            assert (await handle.execute_raw('work')).ok
        await handle.cleanup()
        assert not box.runtime._workspace_reserved_sessions
        assert not box.dirs()
    finally:
        await box.service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('result', list(StartProbeResult))
async def test_failed_start_reaper_releases_only_confirmed_workspaces(tmp_path, result):
    box = LocalBox(tmp_path, capacity=1)
    await box.service.initialize()
    runtime = box.runtime
    await runtime.stop_background_reaper()
    runtime.session_ttl_sec = 0
    normal_start = box.backend.start_session

    async def fail_start(spec):
        raise BoxError('backend start reply lost')

    try:
        box.backend.start_session = fail_start
        box.backend.probe_result = result
        with pytest.raises(BoxError, match='backend start reply lost'):
            await box.handle('a', 'uncertain').create_session()
        box.backend.start_session = normal_start
        async with asyncio.timeout(5):
            while not runtime.event_counts.snapshot().get(f'box.failed_start.probe_{result.value}'):
                await asyncio.sleep(0.01)
        next_handle = box.handle('b', 'next')
        status = await runtime.get_status()
        if result in (StartProbeResult.UNKNOWN, StartProbeResult.LIVE):
            assert status['failed_start_pending'] == 1
            assert status['failed_start_oldest_age_sec'] > 0
            assert runtime._workspace_reserved_sessions and len(box.dirs()) == 1
            (attempt,) = runtime._failed_start_workspaces.values()
            assert attempt.next_probe_at > attempt.failed_at
            with pytest.raises(BoxCapacityExceededError):
                await next_handle.create_session()
        else:
            assert status['failed_start_pending'] == 0
            assert not runtime._workspace_reserved_sessions and not box.dirs()
            await next_handle.create_session()
    finally:
        await runtime.stop_background_reaper()
        await box.service.shutdown()


@pytest.mark.asyncio
async def test_cancel_while_starting_holds_slot_until_backend_is_retired(tmp_path):
    box = LocalBox(tmp_path, capacity=1)
    await box.service.initialize()
    entered, finish_start = asyncio.Event(), asyncio.Event()
    stopping, finish_stop = asyncio.Event(), asyncio.Event()
    normal_start = box.backend.start_session

    async def start(spec):
        entered.set()
        await finish_start.wait()
        return await normal_start(spec)

    async def stop(session):
        stopping.set()
        await finish_stop.wait()

    box.backend.start_session = start
    box.backend.stop_session = stop
    creating = asyncio.create_task(box.handle('a', 'shared').create_session())
    next_handle = box.handle('b', 'shared')
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            creating.cancel()
            with pytest.raises(BoxCapacityExceededError):
                await next_handle.create_session()
            finish_start.set()
            await stopping.wait()
            with pytest.raises(BoxCapacityExceededError):
                await next_handle.create_session()
            finish_stop.set()
            with pytest.raises(asyncio.CancelledError):
                await creating
            assert not box.dirs()
            assert not box.runtime._workspace_reserved_sessions
            await next_handle.create_session()
            await next_handle.cleanup()
    finally:
        finish_start.set()
        finish_stop.set()
        await asyncio.gather(creating, return_exceptions=True)
        await box.service.shutdown()
