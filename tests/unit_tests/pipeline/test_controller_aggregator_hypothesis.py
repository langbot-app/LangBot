"""Generated admission, worker completion and debounce schedules."""

import asyncio
from collections import Counter, defaultdict
from types import SimpleNamespace

import pytest
from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings

from langbot.pkg.pipeline.aggregator import MAX_BUFFER_MESSAGES, MessageAggregator
from langbot.pkg.pipeline.controller import Controller
from langbot.pkg.pipeline.pool import QueryPool
from unit_tests.pipeline.scheduling import make_app, message


@pytest.mark.asyncio
@scaled_settings(max_examples=24, deadline=None)
@given(
    global_cap=st.integers(1, 4),
    session_cap=st.integers(1, 2),
    choices=st.lists(st.integers(0, 8), min_size=1, max_size=10),
)
async def test_controller_saturates_and_recovers_slots(global_cap, session_cap, choices):
    app = make_app(pipeline=global_cap, session=session_cap)
    controller = Controller(app)

    async def keep_queued(query):
        return False

    app.agent_run_orchestrator = SimpleNamespace(try_claim_steering_from_query=keep_queued)

    gates = {}
    starts = []
    active = {}
    started = asyncio.Queue()
    tasks = []
    baseline = asyncio.all_tasks()

    def create_task(coro, **kwargs):
        tasks.append(asyncio.create_task(coro, name=kwargs['name']))
        return SimpleNamespace(task=tasks[-1])

    async def run(query):
        key = query.query_id
        starts.append(key)
        active[key] = asyncio.current_task()
        started.put_nowait(key)
        try:
            assert len(active) <= global_cap
            assert sum(lanes[i] == lanes[key] for i in active) <= session_cap
            if await gates[key] == 'error':
                raise ValueError('test pipeline error')
        finally:
            active.pop(key)

    app.task_mgr = SimpleNamespace(create_task=create_task)
    app.pipeline.run = run
    lanes = {}
    sessions = {}
    for lane in [0, 0, 0, 1, 2, *[choice % 3 for choice in choices]]:
        query = await app.query_pool.add_query(**message(sender=lane))
        sessions[lane] = app.sess_mgr.get_scheduling_session(query)
        lanes[query.query_id] = query.launcher_id
        gates[query.query_id] = asyncio.get_running_loop().create_future()

    remaining = dict(lanes)
    consumer = asyncio.create_task(controller.consumer())
    try:
        async with asyncio.timeout(3):
            for step in range(len(lanes)):
                # Every lane with unfinished work can occupy up to its own cap.
                counts = Counter(remaining.values())
                occupancy = min(global_cap, sum(min(count, session_cap) for count in counts.values()))
                while len(active) < occupancy:
                    await started.get()
                choice = choices[step % len(choices)]
                key = sorted(active)[choice % len(active)]
                worker = active[key]
                if step % 3 == 0:
                    worker.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await worker
                elif step % 3 == 1:
                    gates[key].set_result('error')
                    with pytest.raises(ValueError, match='test pipeline error'):
                        await worker
                else:
                    gates[key].set_result('ok')
                    await worker
                del remaining[key]
            assert Counter(starts) == Counter(lanes.keys())
            assert not active and all(task.done() for task in tasks)
            assert not app.query_pool.queries and not app.query_pool.cached_queries
            assert not app.query_pool.legacy_query_index and not app.query_pool.active_query_count_by_workspace
            assert controller.semaphore._value == global_cap
            assert all(session._semaphore._value == session_cap for session in sessions.values())
    finally:
        consumer.cancel()
        for task in tasks:
            task.cancel()
        await asyncio.gather(consumer, *tasks, return_exceptions=True)
    assert asyncio.all_tasks() == baseline


@pytest.mark.asyncio
@scaled_settings(max_examples=16, deadline=None)
@example(bursts=[(0, 11), (1, 3), (0, 10)])
@given(bursts=st.lists(st.tuples(st.integers(0, 2), st.integers(1, 5)), min_size=1, max_size=5))
async def test_burst_batches_match_session_input(bursts):
    app = make_app()
    policy = {'trigger': {'message-aggregation': {'enabled': True, 'delay': 10}}}
    bot = SimpleNamespace(bot_entity=SimpleNamespace(message_policy=policy, event_bindings=[]))
    app.platform_mgr = SimpleNamespace(find_runtime_bot=lambda *_: bot)
    aggregator = MessageAggregator(app)
    pending = defaultdict(list)
    expected = defaultdict(list)
    baseline = asyncio.all_tasks()
    sequence = 0
    for lane, count in bursts:
        for _ in range(count):
            sequence += 1
            token = f'{lane}/{sequence}'
            await aggregator.add_message(**message(token, sender=lane))
            pending[lane].append(token)
            if len(pending[lane]) == MAX_BUFFER_MESSAGES:
                expected[lane].append(pending.pop(lane))
            # Start the debounce timer before the next arrival cancels it.
            await asyncio.sleep(0)
    await aggregator.flush_all()
    await asyncio.sleep(0)
    for lane, messages in pending.items():
        expected[lane].append(messages)
    actual = defaultdict(list)
    for query in app.query_pool.queries:
        actual[query.launcher_id].append(str(query.message_chain).splitlines())
    assert actual == expected
    assert asyncio.all_tasks() == baseline


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_drain', [True, False], ids=['cancel-drain', 'timer-wins'])
async def test_drain_and_second_session_expiry(monkeypatch, cancel_drain):
    app = make_app()
    expire = asyncio.Event()
    entered, release = asyncio.Event(), asyncio.Event()
    second_entered, second_release = asyncio.Event(), asyncio.Event()
    delivered = asyncio.Event()

    class PausedDelivery(QueryPool):
        async def add_query(self, **kwargs):
            if kwargs['launcher_id'] == 1:
                entered.set()
                await release.wait()
            else:
                second_entered.set()
                await second_release.wait()
            query = await super().add_query(**kwargs)
            if query.launcher_id == 2:
                delivered.set()
            return query

    app.query_pool = PausedDelivery()
    aggregator = MessageAggregator(app)

    # Let the test release timers without wall-clock sleeps.
    async def immediate(*args, **kwargs):
        return True, 0

    monkeypatch.setattr(aggregator, '_get_aggregation_config', immediate)

    async def wait_for_expiry(_app, _workspace, flush):
        await expire.wait()
        await flush()

    monkeypatch.setattr('langbot.pkg.pipeline.aggregator.run_in_workspace_uow', wait_for_expiry)
    for lane in [1, 2]:
        await aggregator.add_message(**message(sender=lane))
    await asyncio.sleep(0)
    drain = asyncio.create_task(aggregator.flush_all())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        if cancel_drain:
            drain.cancel()
            with pytest.raises(asyncio.CancelledError):
                await drain
        expire.set()
        await asyncio.wait_for(second_entered.wait(), timeout=2)
        if not cancel_drain:
            # A new batch at the same key belongs to the next drain.
            expire.clear()
            await aggregator.add_message(**message('later', sender=2))
            release.set()
            await asyncio.sleep(0)
            assert not drain.done()
        second_release.set()
        await asyncio.wait_for(delivered.wait(), timeout=2)
        if not cancel_drain:
            await asyncio.wait_for(drain, timeout=2)
        assert [q.launcher_id for q in app.query_pool.queries] == ([2] if cancel_drain else [1, 2])
        if not cancel_drain:
            await aggregator.flush_all()
            assert [str(q.message_chain) for q in app.query_pool.queries] == ['hello', 'hello', 'later']
    finally:
        release.set()
        second_release.set()
        expire.set()
        await aggregator.flush_all()
        await asyncio.gather(drain, return_exceptions=True)
