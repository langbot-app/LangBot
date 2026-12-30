import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from langbot.pkg.api.http.context import (
    ExecutionContext,
    PrincipalContext,
    PrincipalType,
    RequestContext,
    WorkspaceContext,
)
from langbot.pkg.pipeline import pipelinemgr
from langbot.pkg.pipeline.process import command_settings
from langbot.pkg.pipeline import aggregator as aggregator_module
from langbot.pkg.pipeline.aggregator import MessageAggregator, PendingMessage
from langbot.pkg.pipeline.controller import Controller
from langbot.pkg.pipeline.pool import ExecutionContextMismatchError, ExecutionContextRequiredError
from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.workspace.errors import WorkspaceError, WorkspaceInvariantError
from tests.factories import FakeApp, friend_message_event, mock_adapter, text_chain, text_query


def context(pipeline_uuid='pipeline-1'):
    return ExecutionContext('instance-1', 'workspace-1', 1, pipeline_uuid=pipeline_uuid)


def pipeline_entity(uuid='pipeline-1'):
    return SimpleNamespace(
        uuid=uuid,
        workspace_uuid='workspace-1',
        config={},
        extensions_preferences={'plugins': [], 'mcp_servers': []},
        stages=[],
        name='test pipeline',
    )


def test_pipeline_manager_normalizes_only_trusted_matching_contexts():
    manager = pipelinemgr.PipelineManager(SimpleNamespace())

    assert manager._normalize_execution_context(context(), 'pipeline-1').pipeline_uuid == 'pipeline-1'
    request = RequestContext(
        instance_uuid='instance-1',
        placement_generation=1,
        request_id='request-1',
        auth_type='account',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-1'),
        workspace=WorkspaceContext('workspace-1', 'membership-1', 'owner', frozenset()),
    )
    normalized = manager._normalize_execution_context(request, 'pipeline-1')
    assert normalized.workspace_uuid == 'workspace-1'
    assert normalized.pipeline_uuid == 'pipeline-1'
    with pytest.raises(WorkspaceRequiredError):
        manager._normalize_execution_context(SimpleNamespace(), 'pipeline-1')
    with pytest.raises(WorkspaceRequiredError):
        manager._normalize_execution_context(ExecutionContext('', 'workspace-1', 1), 'pipeline-1')
    with pytest.raises(WorkspaceRequiredError):
        manager._normalize_execution_context(
            ExecutionContext('instance-1', 'workspace-1', 1, pipeline_uuid='other'), 'pipeline-1'
        )


@pytest.mark.asyncio
async def test_runtime_pipeline_rejects_query_without_context_before_policy_binding(mock_app, sample_query):
    runtime_pipeline = pipelinemgr.RuntimePipeline(mock_app, pipeline_entity(), [], context())
    object.__delattr__(sample_query, '_execution_context')

    with pytest.raises(ExecutionContextRequiredError):
        await runtime_pipeline._assert_execution_active(sample_query)


@pytest.mark.asyncio
async def test_runtime_pipeline_rejects_scope_mismatch_before_stage_execution(mock_app, sample_query):
    runtime_pipeline = pipelinemgr.RuntimePipeline(mock_app, pipeline_entity(), [], context())
    object.__setattr__(
        sample_query,
        '_execution_context',
        ExecutionContext('other-instance', 'workspace-1', 1, pipeline_uuid='pipeline-1'),
    )
    sample_query.pipeline_uuid = 'pipeline-1'

    with pytest.raises(WorkspaceInvariantError):
        await runtime_pipeline._assert_execution_active(sample_query)


@pytest.mark.asyncio
async def test_aggregator_requires_context_and_does_not_enqueue_unscoped_message():
    app = FakeApp()
    app.query_pool.resolve_execution_context = AsyncMock(
        side_effect=ExecutionContextRequiredError('A trusted ExecutionContext is required')
    )
    aggregator = MessageAggregator(app)

    with pytest.raises(ExecutionContextRequiredError):
        await aggregator.add_message(
            'bot-1',
            text_query().launcher_type,
            7,
            7,
            friend_message_event(text_chain()),
            text_chain(),
            mock_adapter(),
            pipeline_uuid='pipeline-1',
        )
    assert app.query_pool.add_query.call_count == 0
    assert aggregator.buffers == {}


@pytest.mark.asyncio
async def test_aggregator_enqueues_unaggregated_message_with_resolved_context():
    app = FakeApp()
    app.query_pool.resolve_execution_context = AsyncMock(return_value=context())
    app.query_pool.add_query = AsyncMock()
    aggregator = MessageAggregator(app)

    await aggregator.add_message(
        'bot-1',
        text_query().launcher_type,
        7,
        7,
        friend_message_event(text_chain('hello')),
        text_chain('hello'),
        mock_adapter(),
        execution_context=context(),
        pipeline_uuid=None,
    )

    app.query_pool.add_query.assert_awaited_once()
    assert app.query_pool.add_query.await_args.kwargs['execution_context'] == context()


@pytest.mark.asyncio
async def test_controller_drops_unscoped_query_and_releases_session_slot():
    app = FakeApp()
    app.query_pool = MagicMock()
    app.query_pool.remove_query = AsyncMock()
    app.query_pool.__aenter__ = AsyncMock(return_value=app.query_pool)
    app.query_pool.__aexit__ = AsyncMock(return_value=False)
    session = SimpleNamespace(_semaphore=SimpleNamespace(release=Mock()))
    query = SimpleNamespace(query_id='q-1', variables={})
    controller = Controller(app)

    with pytest.raises(ExecutionContextRequiredError):
        await controller._process_query(query, selected_session=session)

    app.query_pool.remove_query.assert_awaited_once_with(query)
    session._semaphore.release.assert_called_once()


@pytest.mark.parametrize(
    'execution_context',
    [
        None,
        ExecutionContext('', 'workspace-1', 1),
        ExecutionContext('instance-1', '', 1),
        ExecutionContext('instance-1', 'workspace-1', 0),
        ExecutionContext('instance-1', 'workspace-1', 1, pipeline_uuid='other'),
        ExecutionContext('instance-1', 'other-workspace', 1),
    ],
)
def test_runtime_pipeline_constructor_rejects_invalid_contexts(execution_context):
    with pytest.raises(WorkspaceRequiredError):
        pipelinemgr.RuntimePipeline(SimpleNamespace(), pipeline_entity(), [], execution_context)


@pytest.mark.asyncio
async def test_runtime_pipeline_run_rejects_query_scope_before_active_binding(mock_app, sample_query):
    runtime_pipeline = pipelinemgr.RuntimePipeline(mock_app, pipeline_entity(), [], context())
    sample_query.pipeline_uuid = 'pipeline-1'
    object.__setattr__(sample_query, '_execution_context', context())
    sample_query.instance_uuid = 'other-instance'

    with pytest.raises(WorkspaceRequiredError):
        await runtime_pipeline.run(sample_query)


@pytest.mark.parametrize(
    'invalid_context',
    [
        ExecutionContext('', 'workspace-1', 1),
        ExecutionContext('instance-1', '', 1),
        ExecutionContext('instance-1', 'workspace-1', 0),
    ],
)
def test_pipeline_manager_normalizer_rejects_missing_scope_fields(invalid_context):
    with pytest.raises(WorkspaceRequiredError):
        pipelinemgr.PipelineManager(SimpleNamespace())._normalize_execution_context(invalid_context, 'pipeline-1')


@pytest.mark.asyncio
async def test_prepare_pipeline_rejects_entity_from_another_workspace(mock_app):
    manager = pipelinemgr.PipelineManager(mock_app)
    manager.stage_dict = {}
    entity = pipeline_entity()
    entity.workspace_uuid = 'other-workspace'

    with pytest.raises(WorkspaceRequiredError, match='Workspace'):
        await manager.prepare_pipeline(context(), entity)


@pytest.mark.asyncio
async def test_command_settings_uses_runtime_bot_then_falls_back_to_defaults():
    query = text_query('hello')
    query.bot_uuid = 'bot-1'
    app = SimpleNamespace(
        platform_mgr=SimpleNamespace(
            get_bot_by_uuid=AsyncMock(
                return_value=SimpleNamespace(
                    bot_entity=SimpleNamespace(command_settings={'enabled': False, 'prefixes': ['!', '']})
                )
            )
        ),
        logger=Mock(),
    )

    assert await command_settings._resolve_bot_command_settings(app, query) == (False, ['!'])

    app.platform_mgr.get_bot_by_uuid = AsyncMock(side_effect=RuntimeError('stale'))
    app.bot_service = SimpleNamespace(
        get_bot=AsyncMock(return_value={'command_settings': {'enabled': True, 'prefixes': ['#']}})
    )
    assert await command_settings._resolve_bot_command_settings(app, query) == (True, ['#'])
    app.logger.warning.assert_called_once()

    query.variables = {'_bot_command_settings': [False, ['?']]}
    assert await command_settings.get_bot_command_settings(app, query) == (False, ['?'])


@pytest.mark.asyncio
async def test_command_settings_discards_empty_prefixes_from_both_sources():
    query = text_query('hello')
    query.bot_uuid = 'bot-1'
    app = SimpleNamespace(
        platform_mgr=SimpleNamespace(
            get_bot_by_uuid=AsyncMock(
                return_value=SimpleNamespace(
                    bot_entity=SimpleNamespace(command_settings={'enabled': True, 'prefixes': []})
                )
            )
        ),
        logger=Mock(),
    )

    assert await command_settings._resolve_bot_command_settings(app, query) == (True, ['/'])

    app.platform_mgr.get_bot_by_uuid = AsyncMock(side_effect=RuntimeError('stale'))
    app.bot_service = SimpleNamespace(
        get_bot=AsyncMock(return_value={'command_settings': {'enabled': False, 'prefixes': []}})
    )
    assert await command_settings._resolve_bot_command_settings(app, query) == (False, ['/'])


@pytest.mark.asyncio
async def test_command_settings_missing_bot_and_failing_fallback_use_defaults():
    query = SimpleNamespace(bot_uuid=None, variables={})
    assert await command_settings._resolve_bot_command_settings(SimpleNamespace(), query) == (True, ['/'])

    query.bot_uuid = 'bot-1'
    app = SimpleNamespace(
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(side_effect=RuntimeError('broken'))),
        bot_service=SimpleNamespace(get_bot=AsyncMock(side_effect=RuntimeError('offline'))),
    )
    assert await command_settings._resolve_bot_command_settings(app, query) == (True, ['/'])


@pytest.mark.asyncio
async def test_aggregator_delayed_flush_handles_cancel_and_stale_workspace(monkeypatch):
    app = FakeApp()
    aggregator = aggregator_module.MessageAggregator(app)
    key = aggregator._get_aggregation_key(context(), 'bot-1', text_query().launcher_type, 7, None, sender_id=7)

    monkeypatch.setattr(aggregator_module.asyncio, 'sleep', AsyncMock(side_effect=asyncio.CancelledError))
    await aggregator._delayed_flush(key, 0, context())

    async def stale(*_args, **_kwargs):
        raise WorkspaceError('stale')

    monkeypatch.setattr(aggregator_module.asyncio, 'sleep', AsyncMock(return_value=None))
    monkeypatch.setattr(aggregator_module, 'run_in_workspace_uow', stale)
    await aggregator._delayed_flush(key, 0, context())
    app.logger.info.assert_called_once()


@pytest.mark.asyncio
async def test_controller_consumer_claims_steering_then_waits_for_more_work():
    app = FakeApp()
    app.query_pool = MagicMock()
    app.query_pool.queries = [text_query()]
    app.query_pool.__aenter__ = AsyncMock(return_value=app.query_pool)
    app.query_pool.__aexit__ = AsyncMock(return_value=False)
    app.query_pool.remove_query_locked = Mock()
    app.query_pool.condition.wait = AsyncMock(side_effect=asyncio.CancelledError)
    session = SimpleNamespace(_semaphore=SimpleNamespace(locked=Mock(return_value=True)))
    app.sess_mgr.get_scheduling_session = Mock(return_value=session)
    controller = Controller(app)
    controller._try_claim_steering_before_session_slot = AsyncMock(side_effect=[True, False])
    controller._settle_telemetry_handoff = Mock()

    with pytest.raises(asyncio.CancelledError):
        await controller.consumer()
    app.query_pool.remove_query_locked.assert_called_once_with(app.query_pool.queries[0])


@pytest.mark.asyncio
async def test_controller_consumer_waits_again_when_no_query_is_ready():
    app = FakeApp()
    app.query_pool = MagicMock()
    app.query_pool.queries = []
    app.query_pool.__aenter__ = AsyncMock(return_value=app.query_pool)
    app.query_pool.__aexit__ = AsyncMock(return_value=False)
    app.query_pool.condition.wait = AsyncMock(side_effect=[None, asyncio.CancelledError])
    controller = Controller(app)

    with pytest.raises(asyncio.CancelledError):
        await controller.consumer()

    assert app.query_pool.condition.wait.await_count == 2


@pytest.mark.asyncio
async def test_controller_consumer_cleans_up_when_task_creation_fails(monkeypatch):
    app = FakeApp()
    app.query_pool = MagicMock()
    app.query_pool.remove_query = AsyncMock()
    query = text_query()
    app.query_pool.queries = [query]
    app.query_pool.__aenter__ = AsyncMock(return_value=app.query_pool)
    app.query_pool.__aexit__ = AsyncMock(return_value=False)
    app.query_pool.condition.notify_all = Mock()
    session = SimpleNamespace(
        _semaphore=SimpleNamespace(locked=Mock(return_value=False), acquire=AsyncMock(), release=Mock())
    )
    app.sess_mgr.get_scheduling_session = Mock(return_value=session)
    app.task_mgr.create_task = Mock(side_effect=RuntimeError('capacity'))
    controller = Controller(app)
    monkeypatch.setattr(asyncio, 'sleep', AsyncMock(side_effect=asyncio.CancelledError))

    with pytest.raises(asyncio.CancelledError):
        await controller.consumer()
    assert controller.semaphore._value == 10
    app.query_pool.remove_query.assert_awaited_once_with(query)
    session._semaphore.release.assert_called_once()


@pytest.mark.asyncio
async def test_controller_consumer_drops_query_when_global_slot_acquire_is_cancelled():
    app = FakeApp()
    app.query_pool = MagicMock()
    app.query_pool.remove_query = AsyncMock()
    query = text_query()
    app.query_pool.queries = [query]
    app.query_pool.__aenter__ = AsyncMock(return_value=app.query_pool)
    app.query_pool.__aexit__ = AsyncMock(return_value=False)
    app.query_pool.condition.notify_all = Mock()
    session = SimpleNamespace(
        _semaphore=SimpleNamespace(locked=Mock(return_value=False), acquire=AsyncMock(), release=Mock())
    )
    app.sess_mgr.get_scheduling_session = Mock(return_value=session)
    controller = Controller(app)
    controller.semaphore.acquire = AsyncMock(side_effect=asyncio.CancelledError)

    with pytest.raises(asyncio.CancelledError):
        await controller.consumer()

    app.query_pool.remove_query.assert_awaited_once_with(query)
    session._semaphore.release.assert_called_once()


@pytest.mark.asyncio
async def test_controller_dispatches_a_scoped_query_to_its_pipeline():
    app = FakeApp()
    app.query_pool = MagicMock()
    app.query_pool.remove_query = AsyncMock()
    app.query_pool.__aenter__ = AsyncMock(return_value=app.query_pool)
    app.query_pool.__aexit__ = AsyncMock(return_value=False)
    app.query_pool.condition.notify_all = Mock()
    app.workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(
            return_value=SimpleNamespace(instance_uuid='test-instance', placement_generation=1)
        )
    )
    pipeline = SimpleNamespace(run=AsyncMock())
    app.pipeline_mgr = SimpleNamespace(get_pipeline_by_uuid=AsyncMock(return_value=pipeline))
    query = text_query('hello')
    session = SimpleNamespace(_semaphore=SimpleNamespace(release=Mock()))

    await Controller(app)._process_query(query, selected_session=session)

    pipeline.run.assert_awaited_once_with(query)
    app.query_pool.remove_query.assert_awaited_once_with(query)
    session._semaphore.release.assert_called_once()


def test_aggregator_merge_preserves_order_and_rejects_cross_scope_messages():
    app = FakeApp()
    aggregator = MessageAggregator(app)
    first = PendingMessage(
        execution_context=context(),
        bot_uuid='bot-1',
        launcher_type=text_query().launcher_type,
        launcher_id=7,
        sender_id=7,
        message_event=friend_message_event(text_chain('one')),
        message_chain=text_chain('one'),
        adapter=mock_adapter(),
        pipeline_uuid='pipeline-1',
    )
    second = PendingMessage(
        execution_context=context(),
        bot_uuid='bot-1',
        launcher_type=text_query().launcher_type,
        launcher_id=7,
        sender_id=7,
        message_event=friend_message_event(text_chain('two')),
        message_chain=text_chain('two'),
        adapter=mock_adapter(),
        pipeline_uuid='pipeline-1',
    )

    merged = aggregator._merge_messages([first, second])
    assert str(merged.message_chain) == 'one\ntwo'

    second.execution_context = context('other-pipeline')
    with pytest.raises(ExecutionContextMismatchError, match='different execution scopes'):
        aggregator._merge_messages([first, second])
