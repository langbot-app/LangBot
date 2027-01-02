"""A busy conversation can accept steering or queue work, without losing either."""

import asyncio
from types import SimpleNamespace

import pytest

from langbot.pkg.agent.runner.errors import RunnerNotFoundError
from langbot.pkg.core.entities import LifecycleControlScope
from langbot.pkg.pipeline.controller import Controller
from unit_tests.pipeline.scheduling import consuming, enqueue, make_app


@pytest.mark.parametrize(
    'text,group,claim,steering',
    [
        ('hello', False, True, 'hello'),
        ('!list', False, True, None),
        ('!stop', False, True, None),
        ('ordinary chat', True, True, None),
        ('qa: hello', True, True, ' hello'),
        ('qa: hello', True, False, ' hello'),
        ('qa: hello', True, 'unavailable', ' hello'),
        ('qa: !list', True, True, None),
        ('!stop', True, True, None),
        ('@bot !stop', True, True, None),
    ],
)
async def test_followup_while_session_is_busy(text, group, claim, steering):
    app = make_app(pipeline=2)
    rules = {'enabled': True, 'at': True, 'prefix': ['qa:'], 'regexp': [], 'random': 0}
    bot = SimpleNamespace(
        bot_entity=SimpleNamespace(
            message_policy={'trigger': {'group-respond-rules': rules}},
            event_bindings=[],
            command_settings={'enabled': True, 'prefixes': ['!']},
        )
    )

    async def get_bot(*_args):
        return bot

    app.platform_mgr = SimpleNamespace(find_runtime_bot=lambda *_: bot, get_bot_by_uuid=get_bot)
    started, release = asyncio.Event(), asyncio.Event()
    offered, cancelled = [], []

    async def deliver(query):
        app.delivered.append(query)
        if query is running:
            started.set()
            await release.wait()

    async def offer(query):
        offered.append((str(query.message_chain), query.pipeline_config, query.variables))
        if claim == 'unavailable':
            raise RunnerNotFoundError('plugin:missing/runner/default')
        return claim

    async def cancel(query, *args, **kwargs):
        cancelled.append(query)

    async def admin(*args, **kwargs):
        return 2

    app.cmd_mgr = SimpleNamespace(resolve_privilege=admin)
    app.pipeline.run = deliver
    app.agent_run_orchestrator = SimpleNamespace(try_claim_steering_from_query=offer, cancel_active_from_query=cancel)
    running = await enqueue(app, 'first', group=group)
    async with consuming(app):
        await started.wait()
        incoming = await enqueue(app, text.removeprefix('@bot '), group=group, mention=text.startswith('@bot '))
        original = str(incoming.message_chain)
        # A second session can finish while the first is still occupied.
        independent = await enqueue(app, sender=9)
        await independent._completion_event.wait()
        accepted = steering is not None and claim is True
        assert incoming._completion_event.is_set() is accepted
        assert not cancelled and not running._completion_event.is_set()
        assert bool(offered) == (steering is not None)
        for forwarded, config, variables in offered:
            assert forwarded == steering
            assert config['ai']['runner']['id'] == 'plugin:test/runner/default'
            assert {'trigger', 'safety', 'output'} <= set(config)
            assert variables['_pipeline_bound_plugins'] == ['test/runner']
        release.set()
        await running._completion_event.wait()
        await incoming._completion_event.wait()
        assert str(incoming.message_chain) == original
        assert app.delivered == [running, independent] + ([] if accepted else [incoming])
        assert await app.query_pool.get_query('workspace', incoming.query_uuid) is None


async def test_stop_uses_free_session_capacity_without_cancelling_a_run():
    app = make_app(session=2)
    cancellations = []

    async def cancel(*args, **kwargs):
        cancellations.append(args)

    app.agent_run_orchestrator = SimpleNamespace(cancel_active_from_query=cancel)
    query = await enqueue(app, '!stop')
    session = app.sess_mgr.get_scheduling_session(query)
    async with session._semaphore, consuming(app):
        await query._completion_event.wait()
        assert app.delivered == [query]
        assert not cancellations


@pytest.mark.parametrize('limit', ['max_entries_per_workspace', 'max_entries'])
async def test_busy_cache_does_not_block_cached_session_or_lose_head(limit):
    app = make_app(session=2)
    app.instance_config.data['system'] = {'session_retention': {limit: 1}}
    head = await enqueue(app, sender=1)
    cached = await enqueue(app, sender=2)
    session = app.sess_mgr.get_scheduling_session(cached)
    async with consuming(app):
        async with session._semaphore:
            await cached._completion_event.wait()
            assert app.delivered == [cached]
            assert not head._completion_event.is_set()
        async with app.query_pool:
            app.query_pool.condition.notify_all()
        await head._completion_event.wait()
        assert app.delivered == [cached, head]


@pytest.mark.parametrize('after_start', [False, True])
async def test_cancelled_query_releases_both_slots_once(after_start):
    app = make_app()
    started = asyncio.Event()

    async def run(query):
        app.delivered.append(query)
        if query is first:
            started.set()
            await asyncio.Future()

    app.pipeline.run = run
    first = await enqueue(app)
    async with consuming(app):
        if after_start:
            await started.wait()
        # Without the wait the callback is ahead of the worker's first turn.
        app.event_loop.call_soon(app.task_mgr.cancel_by_scope, LifecycleControlScope.PLATFORM)
        await first._completion_event.wait()
        await app.task_mgr.wait_all()
        assert app.delivered == ([first] if after_start else [])
        assert await app.query_pool.get_query('workspace', first.query_uuid) is None
        # Looking up an expired id alone cannot detect an unbounded index of dead turns.
        assert not app.query_pool.legacy_query_index and not app.query_pool.active_query_count_by_workspace
        followup = await enqueue(app)
        await followup._completion_event.wait()
        assert app.delivered[-1] is followup


@pytest.mark.parametrize('failure', ['task-refused', 'cancelled-at-capacity'])
async def test_failed_dispatch_returns_capacity_to_the_next_turn(failure, monkeypatch):
    app = make_app()
    controller = Controller(app)
    dropped = await enqueue(app)
    session = app.sess_mgr.get_scheduling_session(dropped)
    if failure == 'task-refused':

        def refuse(*args, **kwargs):
            raise RuntimeError('capacity')

        with monkeypatch.context() as blocked:
            blocked.setattr(app.task_mgr, 'create_task', refuse)
            async with consuming(app, controller):
                await dropped._completion_event.wait()
    else:
        async with controller.semaphore, consuming(app, controller):
            while not session._semaphore.locked():
                await asyncio.sleep(0)
            assert not dropped._completion_event.is_set()

    assert dropped._completion_event.is_set()
    assert await app.query_pool.get_query('workspace', dropped.query_uuid) is None
    assert not app.delivered
    async with consuming(app, controller):
        next_turn = await enqueue(app)
        await next_turn._completion_event.wait()
        assert app.delivered == [next_turn]
