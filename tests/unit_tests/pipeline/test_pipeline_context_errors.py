"""Trust the captured placement, even if query fields or the active binding change."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.pipeline.aggregator import MessageAggregator
from langbot.pkg.pipeline.pipelinemgr import PipelineManager, RuntimePipeline
from langbot.pkg.pipeline.pool import ExecutionContextRequiredError, get_query_execution_context
from langbot.pkg.workspace.errors import WorkspaceInvariantError
from unit_tests.pipeline.scheduling import SCOPE, enqueue, make_app, message


def chat(workspace='workspace'):
    return SimpleNamespace(
        uuid='chat',
        workspace_uuid=workspace,
        name='Chat',
        config={},
        stages=[],
        extensions_preferences={},
    )


async def test_same_pipeline_is_reachable_from_request_and_execution_context_only_in_its_workspace():
    manager = PipelineManager(make_app())
    request = RequestContext(
        instance_uuid='instance',
        placement_generation=1,
        request_id='r',
        auth_type='account',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account'),
        workspace=WorkspaceContext('workspace', 'membership', 'owner', frozenset()),
    )
    await manager.load_pipeline(request, chat())
    loaded = await manager.get_pipeline_by_uuid(request, 'chat')
    assert loaded is not None
    assert loaded.execution_context == replace(SCOPE, bot_uuid=None, trigger_principal=request.principal)
    assert await manager.get_pipeline_by_uuid(SCOPE, 'chat') is loaded
    with pytest.raises(WorkspaceRequiredError):
        await manager.load_pipeline(SCOPE, chat('other'))
    assert await manager.get_pipeline_by_uuid(request, 'chat') is loaded


@pytest.mark.parametrize(
    'scope',
    [
        None,
        replace(SCOPE, instance_uuid=''),
        replace(SCOPE, workspace_uuid=''),
        replace(SCOPE, placement_generation=0),
        replace(SCOPE, pipeline_uuid='other'),
    ],
)
async def test_invalid_scope_is_rejected_on_lookup_and_construction(scope):
    app = make_app()
    with pytest.raises(WorkspaceRequiredError):
        await PipelineManager(app).get_pipeline_by_uuid(scope, 'chat')
    with pytest.raises(WorkspaceRequiredError):
        RuntimePipeline(app, chat(), [], scope)


async def test_runtime_rejects_inconsistent_entity_or_message_before_delivery():
    app = make_app()
    with pytest.raises(WorkspaceRequiredError):
        RuntimePipeline(app, chat('other'), [], SCOPE)
    runtime = await PipelineManager(app).prepare_pipeline(SCOPE, chat())
    query = await enqueue(app)
    query.instance_uuid = 'other'
    with pytest.raises(WorkspaceRequiredError):
        await runtime.run(query)
    query.instance_uuid = 'instance'
    object.__setattr__(query, '_execution_context', replace(SCOPE, instance_uuid='other'))
    with pytest.raises(WorkspaceInvariantError):
        await runtime.run(query)
    object.__delattr__(query, '_execution_context')
    with pytest.raises(ExecutionContextRequiredError):
        await runtime.run(query)


async def test_only_scoped_messages_can_reach_the_queue_without_a_pipeline():
    app = make_app()
    aggregator = MessageAggregator(app)
    fields = message()
    fields.update(pipeline_uuid=None, execution_context=None)
    with pytest.raises(ExecutionContextRequiredError):
        await aggregator.add_message(**fields)
    fields['execution_context'] = replace(SCOPE, pipeline_uuid=None)
    await aggregator.add_message(**fields)
    [delivered] = app.query_pool.queries
    assert get_query_execution_context(delivered) == replace(SCOPE, pipeline_uuid=None, query_uuid=delivered.query_uuid)


async def test_aggregation_keeps_pipeline_boundaries_and_drops_stale_work_on_drain():
    app = make_app()
    policy = {'trigger': {'message-aggregation': {'enabled': True, 'delay': 10}}}
    bot = SimpleNamespace(bot_entity=SimpleNamespace(message_policy=policy, event_bindings=[]))
    app.platform_mgr = SimpleNamespace(find_runtime_bot=lambda *_: bot)
    aggregator = MessageAggregator(app)
    await aggregator.add_message(**message('first'))
    other = message('other')
    other.update(pipeline_uuid='other', execution_context=replace(SCOPE, pipeline_uuid='other'))
    await aggregator.add_message(**other)
    await aggregator.add_message(**message('last'))
    await aggregator.flush_all()
    assert len(app.query_pool.queries) == 2
    assert {q.pipeline_uuid: str(q.message_chain) for q in app.query_pool.queries} == {
        'chat': 'first\nlast',
        'other': 'other',
    }
    await aggregator.add_message(**message('stale'))
    app.placement = replace(SCOPE, placement_generation=2)
    await aggregator.flush_all()
    assert len(app.query_pool.queries) == 2
