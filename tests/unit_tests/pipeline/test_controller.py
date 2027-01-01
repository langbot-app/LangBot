from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.agent.runner.errors import RunnerNotFoundError
from langbot.pkg.core.entities import LifecycleControlScope
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.message_policy.manager import MessagePolicyManager
from langbot.pkg.pipeline.controller import Controller
from langbot.pkg.pipeline.pool import QueryPool
from langbot.pkg.provider.session.sessionmgr import SessionManager
from unit_tests.pipeline.test_aggregator import execution_context, scoped_message_kwargs


def make_app():
    app = SimpleNamespace()
    app.instance_config = SimpleNamespace(data={'concurrency': {'pipeline': 10}})
    app.bot_service = SimpleNamespace(
        get_bot=AsyncMock(return_value={'command_settings': {'enabled': True, 'prefixes': ['!', '！']}})
    )
    app.logger = MagicMock()
    app.pipeline_mgr = SimpleNamespace()
    app.pipeline_mgr.get_pipeline_by_uuid = AsyncMock()
    app.sess_mgr = SimpleNamespace()
    app.sess_mgr.get_session = AsyncMock(return_value=SimpleNamespace())
    app.agent_run_orchestrator = SimpleNamespace()
    app.agent_run_orchestrator.try_claim_steering_from_query = AsyncMock()
    app.agent_run_orchestrator.cancel_active_from_query = AsyncMock()
    app.cmd_mgr = SimpleNamespace(resolve_privilege=AsyncMock(return_value=1))
    app.message_policy_mgr = MessagePolicyManager(app)
    return app


def use_bot_policy(app, policy):
    """Give every bot the scheduler looks up this message policy."""
    bot = SimpleNamespace(bot_entity=SimpleNamespace(message_policy=policy, event_bindings=[]))
    app.platform_mgr = SimpleNamespace(find_runtime_bot=lambda _context, _bot_uuid: bot)


def make_pipeline():
    return SimpleNamespace(
        pipeline_entity=SimpleNamespace(config={'ai': {'runner': {'id': 'plugin:test/runner/default'}}}),
        bound_plugins=['test/runner'],
        bound_mcp_servers=[],
    )


def make_query(query_id: int, pipeline_uuid: str):
    context = ExecutionContext(
        instance_uuid='instance-test',
        workspace_uuid='workspace-test',
        placement_generation=1,
        pipeline_uuid=pipeline_uuid,
    )
    return SimpleNamespace(
        query_id=query_id,
        pipeline_uuid=pipeline_uuid,
        bot_uuid='bot-test',
        variables={},
        _execution_context=context,
    )


@pytest.mark.asyncio
async def test_try_claim_steering_returns_false_when_runner_lookup_fails():
    app = make_app()
    app.pipeline_mgr.get_pipeline_by_uuid.return_value = make_pipeline()
    app.agent_run_orchestrator.try_claim_steering_from_query.side_effect = RunnerNotFoundError(
        'plugin:missing/runner/default'
    )
    controller = Controller(app)
    query = make_query(1, 'pipeline-001')

    claimed = await controller._try_claim_steering_before_session_slot(query)

    assert claimed is False
    app.logger.warning.assert_called_once()


@pytest.mark.asyncio
async def test_try_claim_steering_sets_pipeline_context_before_claiming():
    app = make_app()
    pipeline = make_pipeline()
    app.pipeline_mgr.get_pipeline_by_uuid.return_value = pipeline
    app.agent_run_orchestrator.try_claim_steering_from_query.return_value = True
    controller = Controller(app)
    query = make_query(2, 'pipeline-002')

    claimed = await controller._try_claim_steering_before_session_slot(query)

    assert claimed is True
    # The Messaging config, with the message policy in effect laid over it.
    assert query.pipeline_config['ai'] is pipeline.pipeline_entity.config['ai']
    assert {'trigger', 'safety', 'output'} <= set(query.pipeline_config)
    assert query.variables['_pipeline_bound_plugins'] == ['test/runner']
    app.agent_run_orchestrator.try_claim_steering_from_query.assert_awaited_once_with(query)


@pytest.mark.asyncio
async def test_busy_command_is_not_claimed_as_steering():
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

    app = make_app()
    app.pipeline_mgr.get_pipeline_by_uuid.return_value = make_pipeline()
    query = make_query(3, 'pipeline-003')
    query.message_chain = MessageChain([Plain(text='!list')])

    claimed = await Controller(app)._try_claim_steering_before_session_slot(query)

    assert claimed is False
    app.agent_run_orchestrator.try_claim_steering_from_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_busy_stop_cannot_cancel_from_chat():
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

    app = make_app()
    app.pipeline_mgr.get_pipeline_by_uuid.return_value = make_pipeline()
    app.agent_run_orchestrator.cancel_active_from_query.return_value = 'run-stop'
    query = make_query(4, 'pipeline-004')
    query.message_chain = MessageChain([Plain(text='!stop')])

    claimed = await Controller(app)._try_claim_steering_before_session_slot(query)

    assert claimed is False
    app.agent_run_orchestrator.cancel_active_from_query.assert_not_awaited()
    app.agent_run_orchestrator.try_claim_steering_from_query.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('text,expected', [('ordinary chat', False), ('qa: hello', True)])
@pytest.mark.parametrize('claim_result', [True, False])
async def test_busy_group_steering_obeys_response_rules(sample_query, text, expected, claim_result):
    from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes, Session
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

    app = make_app()
    app.sess_mgr.get_session.return_value = Session(
        instance_uuid='test-instance',
        workspace_uuid='test-workspace',
        placement_generation=1,
        launcher_type=LauncherTypes.GROUP,
        launcher_id=sample_query.launcher_id,
    )
    pipeline = make_pipeline()
    use_bot_policy(
        app,
        {
            'trigger': {
                'group-respond-rules': {'enabled': True, 'at': True, 'prefix': ['qa:'], 'regexp': [], 'random': 0}
            }
        },
    )
    app.pipeline_mgr.get_pipeline_by_uuid.return_value = pipeline
    app.agent_run_orchestrator.try_claim_steering_from_query.return_value = claim_result
    sample_query.launcher_type = LauncherTypes.GROUP
    sample_query.message_chain = MessageChain([Plain(text=text)])
    claimed = await Controller(app)._try_claim_steering_before_session_slot(sample_query)
    assert claimed is (expected and claim_result), app.logger.warning.call_args
    assert str(sample_query.message_chain) == text
    if expected:
        forwarded = app.agent_run_orchestrator.try_claim_steering_from_query.await_args.args[0]
        assert str(forwarded.message_chain) == ' hello'
    else:
        app.agent_run_orchestrator.try_claim_steering_from_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_busy_group_stop_obeys_group_rules(sample_query):
    from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes, Session
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

    app = make_app()
    app.sess_mgr.get_session.return_value = Session(
        instance_uuid='test-instance',
        workspace_uuid='test-workspace',
        placement_generation=1,
        launcher_type=LauncherTypes.GROUP,
        launcher_id=sample_query.launcher_id,
    )
    pipeline = make_pipeline()
    use_bot_policy(
        app,
        {'trigger': {'group-respond-rules': {'enabled': True, 'at': True, 'prefix': [], 'regexp': [], 'random': 0}}},
    )
    app.pipeline_mgr.get_pipeline_by_uuid.return_value = pipeline
    app.agent_run_orchestrator.cancel_active_from_query.return_value = 'run-group-stop'
    sample_query.launcher_type = LauncherTypes.GROUP
    sample_query.message_chain = MessageChain([Plain(text='!stop')])

    claimed = await Controller(app)._try_claim_steering_before_session_slot(sample_query)

    assert claimed is False
    app.cmd_mgr.resolve_privilege.assert_not_awaited()
    app.agent_run_orchestrator.cancel_active_from_query.assert_not_awaited()
    app.agent_run_orchestrator.try_claim_steering_from_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_busy_group_stop_cannot_cancel_as_legacy_admin(sample_query):
    from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes, Session
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

    app = make_app()
    app.cmd_mgr.resolve_privilege.return_value = 2
    app.sess_mgr.get_session.return_value = Session(
        instance_uuid='test-instance',
        workspace_uuid='test-workspace',
        placement_generation=1,
        launcher_type=LauncherTypes.GROUP,
        launcher_id=sample_query.launcher_id,
    )
    app.pipeline_mgr.get_pipeline_by_uuid.return_value = make_pipeline()
    app.agent_run_orchestrator.cancel_active_from_query.return_value = 'run-admin-stop'
    sample_query.launcher_type = LauncherTypes.GROUP
    sample_query.message_chain = MessageChain([Plain(text='!stop')])

    claimed = await Controller(app)._try_claim_steering_before_session_slot(sample_query)

    assert claimed is False
    app.agent_run_orchestrator.cancel_active_from_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_busy_group_mention_stop_does_not_cancel():
    from langbot_plugin.api.entities.builtin.platform.message import At, MessageChain, Plain

    app = make_app()
    app.pipeline_mgr.get_pipeline_by_uuid.return_value = make_pipeline()
    app.agent_run_orchestrator.cancel_active_from_query.return_value = 'run-mention-stop'
    query = make_query(41, 'pipeline-mention-stop')
    query.launcher_type = SimpleNamespace(value='group')
    query.launcher_id = 'group-1'
    query.sender_id = 'user-1'
    query.message_chain = MessageChain([At(target='bot-1'), Plain(text='!stop')])

    claimed = await Controller(app)._try_claim_steering_before_session_slot(query)

    assert claimed is False
    app.agent_run_orchestrator.cancel_active_from_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_busy_group_command_is_recognized_after_trigger_prefix_is_removed(sample_query):
    from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes, Session
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

    app = make_app()
    app.sess_mgr.get_session.return_value = Session(
        instance_uuid='test-instance',
        workspace_uuid='test-workspace',
        placement_generation=1,
        launcher_type=LauncherTypes.GROUP,
        launcher_id=sample_query.launcher_id,
    )
    pipeline = make_pipeline()
    use_bot_policy(
        app,
        {
            'trigger': {
                'group-respond-rules': {'enabled': True, 'at': False, 'prefix': ['qa:'], 'regexp': [], 'random': 0}
            }
        },
    )
    app.pipeline_mgr.get_pipeline_by_uuid.return_value = pipeline
    sample_query.launcher_type = LauncherTypes.GROUP
    sample_query.message_chain = MessageChain([Plain(text='qa: !list')])

    claimed = await Controller(app)._try_claim_steering_before_session_slot(sample_query)

    assert claimed is False
    app.agent_run_orchestrator.try_claim_steering_from_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_unhandled_stop_uses_an_available_second_session_slot():
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

    app = make_app()
    app.query_pool = QueryPool()
    session = SimpleNamespace(_semaphore=asyncio.Semaphore(2))
    app.sess_mgr.get_scheduling_session = Mock(return_value=session)
    app.persistence_mgr = SimpleNamespace(mode=SimpleNamespace(value='oss'))
    app.workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(
            return_value=SimpleNamespace(
                instance_uuid='instance-test',
                workspace_uuid='workspace-test',
                placement_generation=1,
            )
        )
    )
    runtime_pipeline = SimpleNamespace(run=AsyncMock())
    app.pipeline_mgr.get_pipeline_by_uuid = AsyncMock(return_value=runtime_pipeline)
    app.agent_run_orchestrator.cancel_active_from_query.return_value = 'run-already-active'

    worker_tasks = []
    task_created = asyncio.Event()

    def create_task(coro, **_kwargs):
        task = asyncio.create_task(coro)
        worker_tasks.append(task)
        task_created.set()
        return SimpleNamespace(task=task)

    app.task_mgr = SimpleNamespace(create_task=create_task)
    query = Mock()
    query.query_id = 5
    query.bot_uuid = 'bot-test'
    query.pipeline_uuid = 'pipeline-stop'
    query.message_chain = MessageChain([Plain(text='!stop')])
    query.variables = {}
    query._execution_context = ExecutionContext(
        instance_uuid='instance-test',
        workspace_uuid='workspace-test',
        placement_generation=1,
        pipeline_uuid='pipeline-stop',
    )

    with patch('langbot.pkg.pipeline.pool.pipeline_query.Query', return_value=query):
        await app.query_pool.add_query(
            bot_uuid='bot-test',
            launcher_type=Mock(),
            launcher_id='launcher-test',
            sender_id='sender-test',
            message_event=Mock(),
            message_chain=query.message_chain,
            adapter=Mock(),
            pipeline_uuid='pipeline-stop',
            execution_context=query._execution_context,
        )

    controller = Controller(app)
    consumer_task = asyncio.create_task(controller.consumer())
    try:
        await asyncio.wait_for(task_created.wait(), timeout=1)
        await asyncio.wait_for(worker_tasks[0], timeout=1)
    finally:
        consumer_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer_task

    app.agent_run_orchestrator.cancel_active_from_query.assert_not_awaited()
    runtime_pipeline.run.assert_awaited_once_with(query)
    assert session._semaphore._value == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', ['max_entries_per_workspace', 'max_entries'])
async def test_full_cache_schedules_cached_query_then_retries_head(limit):
    from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes

    app = make_app()
    app.instance_config.data = {
        'concurrency': {'session': 2, 'pipeline': 3},
        'system': {'session_retention': {limit: 1}},
    }
    pool = app.query_pool = QueryPool()
    app.sess_mgr = SessionManager(app)
    head, cached = make_query(1, 'p'), make_query(2, 'p')
    for query in (head, cached):
        query.launcher_type = LauncherTypes.PERSON
        query.launcher_id = query.sender_id = str(query.query_id)
    session = app.sess_mgr.get_scheduling_session(cached)
    await session._semaphore.acquire()
    pool.queries.extend([head, cached])
    events = []

    def dispatch(coro, *, name, **kwargs):
        coro.close()
        events.append(name)
        if name == 'query-1':
            raise asyncio.CancelledError
        return SimpleNamespace(task=Mock())

    async def release_on_wait():
        if 'wait' in events:
            raise asyncio.CancelledError
        events.append('wait')
        session._semaphore.release()
        session._semaphore.release()

    app.task_mgr = SimpleNamespace(create_task=dispatch)
    with (
        patch.object(pool.condition, 'wait', side_effect=release_on_wait),
        patch('langbot.pkg.pipeline.controller.asyncio.sleep', side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        await Controller(app).consumer()

    assert events == ['query-2', 'wait', 'query-1']
    assert pool.queries == []
    assert app.sess_mgr.session_list == [app.sess_mgr.get_scheduling_session(head)]
    app.logger.error.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('after_start', [False, True])
async def test_cancelled_query_releases_both_slots_once(after_start):
    app = make_app()
    app.instance_config.data['concurrency'] = {'pipeline': 1, 'session': 1}
    app.event_loop = asyncio.get_running_loop()
    app.persistence_mgr = None
    app.task_mgr = AsyncTaskManager(app)
    app.sess_mgr = SessionManager(app)
    pool = app.query_pool = QueryPool()
    controller = Controller(app)
    context = execution_context(pipeline_uuid='pipe')
    controller._assert_query_execution_active = AsyncMock(return_value=context)

    async def enqueue():
        message = scoped_message_kwargs(context)
        message['adapter'] = None
        query = await pool.add_query(**message)
        object.__setattr__(query, '_completion_event', asyncio.Event())
        return query

    first = await enqueue()
    session = app.sess_mgr.get_scheduling_session(first)
    started = asyncio.Event()
    calls = []

    async def run(query):
        calls.append(query.query_id)
        if query is first:
            started.set()
            await asyncio.Future()

    app.pipeline_mgr.get_pipeline_by_uuid.return_value = SimpleNamespace(run=run)
    consumer = asyncio.create_task(controller.consumer())
    try:
        async with asyncio.timeout(3):
            if after_start:
                await started.wait()
            # Without the wait above, the consumer queues its worker behind this callback.
            app.event_loop.call_soon(app.task_mgr.cancel_by_scope, LifecycleControlScope.PLATFORM)
            await first._completion_event.wait()
            await app.task_mgr.wait_all()
            assert app.task_mgr.tasks[0].task.cancelled()
            assert calls == ([first.query_id] if after_start else [])
            assert not pool.cached_queries and not pool.legacy_query_index
            assert not pool.active_query_count_by_workspace
            assert session._semaphore._value == controller.semaphore._value == 1

            followup = await enqueue()
            await followup._completion_event.wait()
            assert calls[-1] == followup.query_id
            assert session._semaphore._value == controller.semaphore._value == 1
    finally:
        consumer.cancel()
        app.task_mgr.cancel_by_scope(LifecycleControlScope.PLATFORM)
        await asyncio.gather(consumer, return_exceptions=True)
        await app.task_mgr.wait_all()


@pytest.mark.asyncio
async def test_consumer_transfers_query_from_queue_to_running_task():
    app = make_app()
    app.query_pool = QueryPool()
    session = SimpleNamespace(_semaphore=asyncio.Semaphore(1))
    app.sess_mgr.get_scheduling_session = Mock(return_value=session)
    app.persistence_mgr = SimpleNamespace(mode=SimpleNamespace(value='oss'))
    app.workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(
            return_value=SimpleNamespace(
                instance_uuid='instance-test',
                workspace_uuid='workspace-test',
                placement_generation=1,
            )
        )
    )
    runtime_pipeline = SimpleNamespace(run=AsyncMock())
    app.pipeline_mgr.get_pipeline_by_uuid = AsyncMock(return_value=runtime_pipeline)

    worker_tasks = []
    task_created = asyncio.Event()

    def create_task(coro, **_kwargs):
        task = asyncio.create_task(coro)
        worker_tasks.append(task)
        task_created.set()
        return SimpleNamespace(task=task)

    app.task_mgr = SimpleNamespace(create_task=create_task)

    query = Mock()
    query.query_id = 0
    query.bot_uuid = 'bot-test'
    query.pipeline_uuid = 'pipeline-test'
    context = ExecutionContext(
        instance_uuid='instance-test',
        workspace_uuid='workspace-test',
        placement_generation=1,
    )
    with patch('langbot.pkg.pipeline.pool.pipeline_query.Query', return_value=query):
        query = await app.query_pool.add_query(
            bot_uuid='bot-test',
            launcher_type=Mock(),
            launcher_id='launcher-test',
            sender_id='sender-test',
            message_event=Mock(),
            message_chain=Mock(),
            adapter=Mock(),
            pipeline_uuid='pipeline-test',
            execution_context=context,
        )

    controller = Controller(app)
    consumer_task = asyncio.create_task(controller.consumer())
    try:
        await asyncio.wait_for(task_created.wait(), timeout=1)
        await asyncio.wait_for(worker_tasks[0], timeout=1)
    finally:
        consumer_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer_task

    runtime_pipeline.run.assert_awaited_once_with(query)
    assert app.query_pool.queries == []
    assert app.query_pool.cached_queries == {}
    assert app.query_pool.active_query_count_by_workspace == {}
    assert session._semaphore._value == 1
    app.sess_mgr.get_session.assert_not_awaited()
    assert controller.semaphore._value == 10
    app.logger.error.assert_not_called()
