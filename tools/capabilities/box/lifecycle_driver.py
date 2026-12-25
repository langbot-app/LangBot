"""Real Core and SDK lifecycle paths with only provider IO simulated."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import datetime as dt
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from langbot_plugin.box import admission_queue, capacity, runtime, timeout_retirement
from langbot_plugin.box.errors import (
    BoxCapacityExceededError,
    BoxError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxValidationError,
)
from langbot_plugin.box.models import BoxExecutionStatus, BoxSpec
from langbot_plugin.box.start_recovery import StartProbeResult as Probe
from langbot_plugin.box.tenancy import namespace_session_id

from langbot.pkg.box import service
from langbot.pkg.box.binding import run_context
from langbot.pkg.box.managed_turn import ManagedBoxTurn
from langbot.pkg.box.runner import RunnerBoxService
from sdk.tests.box.lifecycle_model import (
    check_directories,
    check_slots,
    close_runtime,
    inline_io,
    late_upload,
    managed_runtime,
    wait_for_pause,
)
from tools.base.deterministic_clock import VirtualClock

try:
    import tests.utils.box as fixtures
except ModuleNotFoundError as exc:
    if exc.name not in ('tests.utils', 'tests.utils.box'):
        raise
    # Joint pytest collection may load sdk/tests as "tests". Root pytest.ini also exposes tests/ directly.
    from utils import box as fixtures

CTX = fixtures.BOX_ACTION_CONTEXT


class LifecycleDriver:
    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.clock = VirtualClock(time.monotonic())
        self.backend = fixtures.FakeBackend(Mock())
        self.backend.name = 'docker'
        self.fail_start = False
        self.violations = []

    def hook(self, target, method):
        original = getattr(target, method)

        async def wrapped(*args, **kwargs):
            await self.scheduler.checkpoint(method)
            try:
                check_slots(self.rt, CTX)
                check_slots(self.cloud, self.ctx)
            except AssertionError as exc:
                # Provider failures can be caught by recovery or reconnect loops.
                self.violations.append(exc)
                raise
            if method == 'start_session' and self.fail_start:
                raise RuntimeError('uncertain start')
            result = await original(*args, **kwargs)
            if method == 'cleanup_run_files':
                await self.scheduler.checkpoint('cleanup.complete')
            if method == 'exec' and args[1].cmd == 'slow':
                return result.model_copy(update={'status': BoxExecutionStatus.TIMED_OUT})
            return result

        setattr(target, method, wrapped)

    @asynccontextmanager
    async def simulation(self):
        baseline = asyncio.all_tasks()
        async with AsyncExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory()))
            stack.enter_context(inline_io(asyncio.get_running_loop()))
            # Admission deadlines and provider start checks must share the virtual clock.
            for module in (admission_queue, capacity, runtime, timeout_retirement):
                stack.enter_context(patch.object(module, 'time', self.clock))
            self.rt = runtime.BoxRuntime(self.backend.logger, backends=[self.backend], data_dir=root / 'local')
            self.rt.start_background_reaper = lambda: None
            stack.push_async_callback(close_runtime, self.rt)
            client = fixtures.InProcessBoxRuntimeClient(self.backend.logger, self.rt, namespace_sessions=True)
            self.service = service.BoxService(fixtures.make_app(self.backend.logger), client=client)
            await self.service.initialize()
            stack.push_async_callback(self.service.shutdown)
            assert self.service._available, self.service._connector_error
            self.rt.max_sessions = 2
            self.cloud, self.provider, self.ctx, self.spec = await managed_runtime(root / 'managed')
            stack.push_async_callback(close_runtime, self.cloud)
            for method in ('start_session', 'exec', 'stop_session', 'probe_failed_start'):
                self.hook(self.backend, method)
            for method in ('start_session', 'pause_managed_session', 'resume_managed_session', 'stop_session'):
                self.hook(self.provider, method)
            self.hook(client, 'cleanup_run_files')
            self.hook(self.service, '_verify_cloud_runtime')
            self.hook(self.service, '_sync_runtime_max_sessions')
            try:
                yield self
            except BaseException:
                self.scheduler.abort_script()
                raise
        self.scheduler.assert_drained()
        assert not self.provider.rows and not self.cloud._managed_recovery._owners()
        assert not asyncio.all_tasks() - baseline

    def check(self):
        if self.violations:
            raise self.violations[0]
        for rt, context in ((self.rt, CTX), (self.cloud, self.ctx)):
            check_slots(rt, context)
            check_directories(rt)
            assert not rt._active_exec_counts and not rt._session_leases
            assert not rt._creating_session_tasks and not rt._closing_sessions
            assert all(not s.managed_turns for s in rt._sessions.values())
        assert not self.provider.rows and not self.cloud._sessions
        self.scheduler.assert_drained()

    async def create_race(self):
        async def contender(i):
            await self.scheduler.checkpoint(f'create.{i}')
            try:
                return await self.rt.create_session(BoxSpec(session_id=f's{i}'), CTX)
            except BoxCapacityExceededError:
                return None

        results = await asyncio.gather(*(contender(i) for i in range(3)))
        assert sum(row is not None for row in results) == 2
        check_slots(self.rt, CTX)
        for sid in list(self.rt._sessions):
            await self.rt.delete_session(sid)

    async def execution(self, outcome):
        spec = BoxSpec(session_id='exec', cmd='slow' if outcome == 'timeout' else 'true')
        await self.rt.create_session(spec, CTX)
        with self.scheduler.hold('exec') as entered:
            active = asyncio.create_task(self.rt.execute(spec, CTX))
            await entered.wait()
            queued = asyncio.create_task(self.rt.execute(spec.model_copy(update={'cmd': 'queued'}), CTX))
            await asyncio.sleep(0)
            assert self.rt._active_exec_counts[spec.session_id] == 2
            if outcome == 'cancel':
                active.cancel()
        if outcome == 'cancel':
            with pytest.raises(asyncio.CancelledError):
                await active
        else:
            assert (await active).status == BoxExecutionStatus.TIMED_OUT
        with pytest.raises(BoxSessionNotFoundError):
            await queued
        assert ('exec', 'queued') not in self.backend.exec_calls
        assert not self.rt._sessions

    async def cancelled_start(self):
        with self.scheduler.hold('start_session') as entered:
            task = asyncio.create_task(self.rt.create_session(BoxSpec(session_id='late'), CTX))
            await entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            assert self.rt._occupied_session_slots() == 1
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not self.rt._occupied_session_slots()
        assert self.backend.stop_calls[-1] == 'late'

    async def lease(self):
        spec = BoxSpec(session_id=namespace_session_id(CTX, 'lease'), idle_ttl_sec=1)
        await self.rt.create_session(spec, CTX)
        await late_upload(self.rt, spec, CTX, self.scheduler.checkpoint)
        self.rt._sessions[spec.session_id].info.last_used_at -= dt.timedelta(seconds=2)
        async with self.rt._lock:
            tasks = await self.rt._reap_expired_sessions_locked()
        assert len(tasks) == 1
        await asyncio.gather(*tasks)

    async def failed_start(self, probe):
        spec = BoxSpec(session_id='failed', workspace_max_sessions=1)
        with patch.object(self, 'fail_start', True), pytest.raises(RuntimeError, match='uncertain start'):
            await self.rt.create_session(spec, CTX)
        for result in (Probe(probe), Probe.STOPPED):
            check_slots(self.rt, CTX)
            check_directories(self.rt)
            with pytest.raises(BoxError, match='fenced'):
                await self.rt.create_session(spec, CTX)
            with pytest.raises(BoxCapacityExceededError):
                await self.rt.create_session(spec.model_copy(update={'session_id': 'other'}), CTX)
            self.backend.probe_result = result
            self.clock.advance(301)
            with self.scheduler.hold('probe_failed_start') as entered:
                task = asyncio.create_task(self.rt._reconcile_failed_starts())
                await entered.wait()
                await self.rt._reconcile_failed_starts()
                assert self.rt._occupied_session_slots() == 1
            await task
        assert not self.rt._failed_start_workspaces

    async def bindings(self):
        runner = RunnerBoxService(self.service)
        queries = fixtures.make_query(1), fixtures.make_query(2)
        for query in queries:
            run_context(query).binding = None
            await runner.open(fixtures.BOX_CONTEXT, query, str(query.query_id), {'reuse_key': 'shared'})
        return queries

    async def sibling_timeout(self, close=False, duplicate=False):
        a, b = await self.bindings()
        first, second = run_context(a), run_context(b)
        old = first.binding.session_generation
        sid = first.binding.session_id
        execute = self.service.execute_tool
        assert (await execute({'command': 'slow'}, a))['status'] == 'timed_out'
        starts = len(self.backend.start_calls)

        async def recover(i, query):
            await self.scheduler.checkpoint(f'sibling.{i}')
            return await execute({'command': f'next{i}'}, query)

        if close:
            with self.scheduler.hold('start_session') as entered:
                task = asyncio.create_task(recover(0, a))
                await entered.wait()
                first.close()
            with pytest.raises(BoxValidationError):
                await task
            assert first.binding.session_generation == old
            assert self.backend.exec_calls[-1][1] == 'slow'
        elif duplicate:
            client = self.service.client
            original = client.execute

            async def delayed_reply(spec, **kwargs):
                try:
                    return await original(spec, **kwargs)
                except BoxSessionRetiredByTimeoutError:
                    if spec.cmd == 'next2':
                        await self.scheduler.checkpoint('retired.reply')
                    raise

            with patch.object(client, 'execute', delayed_reply):
                with self.scheduler.hold('retired.reply') as entered:
                    pending = asyncio.create_task(recover(2, b))
                    await entered.wait()
                    assert (await recover(1, b))['ok']
                assert (await pending)['ok']
            assert (await recover(0, a))['ok']
            assert first.binding.session_generation == second.binding.session_generation != old
        else:
            results = await asyncio.gather(recover(0, a), recover(1, b))
            assert all(row['ok'] for row in results)
            assert first.binding.session_generation == second.binding.session_generation != old
        assert len(self.backend.start_calls) == starts + 1
        await self.service.client.delete_session(sid, action_context=CTX)
        before = len(self.backend.exec_calls)
        with pytest.raises(BoxSessionNotFoundError):
            await execute({'command': 'deleted'}, b)
        assert len(self.backend.exec_calls) == before and not self.rt._sessions

    async def cleanup(self):
        a, _ = await self.bindings()
        sid = run_context(a).binding.session_id
        start = len(self.scheduler.trace)
        with self.scheduler.hold('cleanup_run_files') as entered:
            task = asyncio.create_task(self.service.cleanup_run_files(a))
            await entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert 'cleanup.complete' in self.scheduler.trace[start:]
        await self.service.client.delete_session(sid, action_context=CTX)

    async def reconnect(self, stage):
        connector = Mock(reconnect=AsyncMock())
        box = self.service

        async def delay(seconds):
            self.clock.advance(seconds)
            await self.scheduler.checkpoint('backoff')

        with patch.object(service, 'asyncio', Mock(wraps=asyncio, sleep=delay)):
            with self.scheduler.hold(stage) as entered:
                await box._on_runtime_disconnect(connector)
                task = box._reconnect_task
                await entered.wait()
                await box._on_runtime_disconnect(connector)
                assert not box._available
            await task
        assert connector.reconnect.await_count == 2 and box._available

    async def managed(self, fault):
        rt, ctx, spec = self.cloud, self.ctx, self.spec
        sid = spec.session_id
        turn = ManagedBoxTurn('run', ctx)
        self.provider.lose_pause = fault == 'pause_unknown'

        async def create(token):
            row = await rt.create_session(spec.model_copy(update={'managed_turn_id': token}), ctx)
            await self.scheduler.checkpoint('acquire.reply')
            return row

        with self.scheduler.hold('acquire.reply') as entered:
            acquisition = asyncio.create_task(turn.acquire(rt, create))
            await entered.wait()
            session = rt._sessions[sid]
            assert session.managed_turns == {turn.id}
            if fault in ('finish', 'cancel'):
                if fault == 'cancel':
                    acquisition.cancel()
                await turn.finish(rt)
        if fault == 'pause_checkpoint':
            await acquisition
            session.managed_turns.clear()
            session.meter = SimpleNamespace(
                lock=asyncio.Lock(),
                due=lambda _ts: True,
                confirm=AsyncMock(return_value=False),
                emit=AsyncMock(),
                resume=AsyncMock(return_value=True),
            )
            with self.scheduler.hold('pause_managed_session') as pausing:
                pause_task = asyncio.create_task(rt._pause_managed_session(session))
                await pausing.wait()
                assert session.pause_state == 'pausing'
                await rt.emit_active_usage_checkpoints(now=time.time())
                assert rt._sessions.get(sid) is session and not session.closing
                assert session.pause_state == 'pausing'
            await pause_task
            assert session.pause_state == 'paused'
            check_slots(rt, ctx)
            await rt.delete_session(sid)
            return
        if fault in ('finish', 'cancel'):
            with pytest.raises(asyncio.CancelledError if fault == 'cancel' else BoxValidationError):
                await acquisition
        else:
            await acquisition
            await turn.finish(rt)
        await wait_for_pause(rt, sid)
        assert not turn.receipts and not turn._uncertain and session.managed_turns == set()
        assert session.pause_state == ('pause_unknown' if self.provider.lose_pause else 'paused')
        assert rt._occupied_session_slots() == int(self.provider.lose_pause)
        check_slots(rt, ctx)
        generation = session.info.session_generation
        second = ManagedBoxTurn('second', ctx)
        await second.bind(rt, 'second', sid, generation)
        result = await rt.execute(spec.model_copy(update={'expected_session_generation': generation}), ctx)
        assert result.ok and rt._sessions[sid] is session and session.pause_state == 'active'
        await second.finish(rt)
        assert not second.receipts and not session.managed_turns
        if fault == 'kill':
            with patch.object(self.provider, 'reject_kill', True), pytest.raises(BoxError, match='Unconfirmed kill'):
                await rt.delete_session(sid)
            assert self.provider.rows and rt._occupied_session_slots() == 1
        await wait_for_pause(rt, sid)
        await rt.delete_session(sid)
