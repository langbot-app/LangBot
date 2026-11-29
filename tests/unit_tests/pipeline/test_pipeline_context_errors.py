from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.pipeline import pipelinemgr
from langbot.pkg.pipeline.aggregator import MessageAggregator, PendingMessage
from langbot.pkg.pipeline.controller import Controller
from langbot.pkg.pipeline.pool import ExecutionContextMismatchError, ExecutionContextRequiredError
from langbot.pkg.api.http.authz import WorkspaceRequiredError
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

    with pytest.raises(ExecutionContextMismatchError):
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
    app.query_pool.remove_query = AsyncMock()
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
