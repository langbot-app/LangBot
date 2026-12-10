"""Exercise task tracking with an owned event loop and cooperative workers."""

import asyncio
import inspect
from collections.abc import Coroutine
from dataclasses import dataclass
from types import SimpleNamespace

from hypothesis import strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule

from langbot.pkg.core.entities import LifecycleControlScope
from langbot.pkg.core.taskmgr import AsyncTaskManager, TaskWrapper


@dataclass
class Worker:
    wrapper: TaskWrapper
    body: Coroutine
    gate: asyncio.Future
    instance: str
    workspace: str
    generation: int
    cancelled: bool = False


instances = st.sampled_from(('i1', 'i2'))
workspaces = st.sampled_from(('a', 'b'))
generations = st.integers(1, 2)


class Lifecycle(RuleBasedStateMachine):
    handles = Bundle('handles')

    def __init__(self):
        super().__init__()
        self.loop = asyncio.new_event_loop()
        retention = {'completed_limit': 2, 'max_active_user_tasks_per_workspace': 64}
        config = SimpleNamespace(data={'system': {'task_retention': retention}})
        self.manager = AsyncTaskManager(SimpleNamespace(event_loop=self.loop, instance_config=config))
        self.workers = []

    @rule(
        target=handles,
        user=st.booleans(),
        instance=instances,
        workspace=workspaces,
        generation=generations,
        cleanup_turns=st.integers(0, 3),
    )
    def spawn(self, user, instance, workspace, generation, cleanup_turns):
        gate = self.loop.create_future()

        async def run():
            try:
                if await gate:
                    raise ValueError('worker failed')
                return 'finished'
            finally:
                for _ in range(cleanup_turns):
                    await asyncio.sleep(0)

        body = run()
        create = self.manager.create_user_task if user else self.manager.create_task
        wrapper = create(body, instance_uuid=instance, workspace_uuid=workspace, placement_generation=generation)
        worker = Worker(wrapper, body, gate, instance, workspace, generation)
        self.workers.append(worker)
        return worker

    @rule()
    def tick(self):
        self.loop.call_soon(self.loop.stop)
        self.loop.run_forever()

    @rule(worker=handles, fail=st.booleans())
    def finish(self, worker, fail):
        if not worker.gate.done():
            worker.gate.set_result(fail)

    @rule(worker=handles)
    def cancel(self, worker):
        self.manager.cancel_task(worker.wrapper.id)
        worker.cancelled |= not worker.wrapper.task.done()

    @rule(instance=instances, workspace=workspaces, generation=st.one_of(st.none(), generations))
    def cancel_workspace(self, instance, workspace, generation):
        for worker in self.workers:
            wrapper = self.manager.get_task_by_id(
                worker.wrapper.id, instance_uuid=instance, workspace_uuid=workspace, placement_generation=generation
            )
            if wrapper:
                wrapper.cancel()
            if (worker.instance, worker.workspace) == (instance, workspace) and generation in (None, worker.generation):
                worker.cancelled |= not worker.wrapper.task.done()

    @invariant()
    def tracking_matches_workers(self):
        active = {w.wrapper.task for w in self.workers if not w.wrapper.task.done()}
        assert asyncio.all_tasks(self.loop) == active
        assert {w.task for w in self.manager.tasks if not w.task.done()} == active
        for worker in self.workers:
            task = worker.wrapper.task
            if task.done():
                assert task.cancelled() == worker.cancelled
                if not worker.cancelled:
                    if worker.gate.result():
                        assert isinstance(task.exception(), ValueError)
                    else:
                        assert task.result() == 'finished'
            else:
                assert bool(task.cancelling()) == worker.cancelled

    @rule()
    def shutdown(self):
        self.manager.cancel_by_scope(LifecycleControlScope.APPLICATION)
        for worker in self.workers:
            worker.cancelled |= not worker.wrapper.task.done()
        self.loop.run_until_complete(asyncio.wait_for(self.manager.wait_all(), timeout=2))
        assert all(inspect.getcoroutinestate(worker.body) == inspect.CORO_CLOSED for worker in self.workers)
        assert not asyncio.all_tasks(self.loop)
        assert len(self.manager.tasks) == min(len(self.workers), 2)
        self.tracking_matches_workers()

    def teardown(self):
        try:
            self.shutdown()
        finally:
            self.loop.close()


TestTaskLifecycle = Lifecycle.TestCase
TestTaskLifecycle.settings = scaled_settings(max_examples=45, stateful_step_count=25, deadline=None)


async def test_wait_all_drains_tasks_registered_after_wait_started():
    loop = asyncio.get_running_loop()
    manager = AsyncTaskManager(SimpleNamespace(event_loop=loop, instance_config=SimpleNamespace(data={})))
    first = manager.create_task(asyncio.Event().wait())
    drain = asyncio.create_task(manager.wait_all())
    await asyncio.sleep(0)
    release_cleanup = asyncio.Event()
    cleaning = asyncio.Event()

    async def late_worker():
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release_cleanup.wait()

    late = manager.create_user_task(late_worker())
    await asyncio.sleep(0)
    try:
        manager.cancel_by_scope(LifecycleControlScope.APPLICATION)
        await asyncio.wait_for(cleaning.wait(), 1)
        await asyncio.sleep(0)
        assert first.task.cancelled()
        assert not drain.done()
        release_cleanup.set()
        await asyncio.wait_for(drain, 1)
        assert late.task.cancelled()
    finally:
        release_cleanup.set()
        for task in (first.task, late.task, drain):
            if not task.done():
                task.cancel()
        await asyncio.gather(first.task, late.task, drain, return_exceptions=True)


async def test_cancel_before_start_closes_workspace_body_with_commit_gate():
    loop = asyncio.get_running_loop()

    class PendingTransaction:
        def create_after_commit_gate(self):
            return loop.create_future()

    manager = AsyncTaskManager(
        SimpleNamespace(
            event_loop=loop,
            instance_config=SimpleNamespace(data={}),
            persistence_mgr=PendingTransaction(),
        )
    )
    body = asyncio.Event().wait()
    wrapper = manager.create_user_task(body, workspace_uuid='a')
    manager.cancel_task(wrapper.id)
    await manager.wait_all()
    assert wrapper.task.cancelled()
    assert inspect.getcoroutinestate(body) == inspect.CORO_CLOSED
