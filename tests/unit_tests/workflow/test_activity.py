"""Activity configuration belongs to individual workflow Agent runs."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.pipeline import activity
from langbot.pkg.workflow.agents import run_agent
from langbot.pkg.workflow.graph import validate
from langbot.pkg.workflow.runtime import WorkflowRuntime
from tests.unit_tests.test_pipeline_activity import setup
from tests.unit_tests.workflow.test_flow import node, path


@pytest.mark.parametrize('test_mode,has_target', [(True, False), (False, True), (False, False)])
async def test_agent_settings_are_isolated_even_when_answers_are_collected(monkeypatch, test_mode, has_target):
    ap, _, language = setup(monkeypatch, {'activity-enabled': True})
    context = ExecutionContext(instance_uuid='i', workspace_uuid='workspace-a', placement_generation=1)
    runtime = WorkflowRuntime(context, test=test_mode, notice_sender=AsyncMock() if has_target else None)
    seen = []

    async def run(envelope, binding, *, adapter_context):
        seen.append(adapter_context)
        query = SimpleNamespace(**adapter_context, pipeline_config={'output': {'misc': {'activity-enabled': True}}})
        await activity.notify_activity(ap, query, 'tool', binding.binding_id, source='mcp', source_name='Search')
        await activity.notify_activity(ap, query, 'knowledge', 'Docs')
        yield SimpleNamespace(content='answer')

    ap.agent_run_orchestrator = SimpleNamespace(run=run)
    enabled = {'activity-enabled': True, 'activity-show-source': True, 'activity-knowledge': False}
    for ident, settings in [('enabled', enabled), ('disabled', {})]:
        result = await run_agent(
            ap,
            runtime,
            {},
            config={'runner': {'id': 'plugin:a/b/c'}, 'runner_config': {'plugin:a/b/c': {}}, 'activity': settings},
            text='question',
            deliver=False,
            use_history=False,
            step_id=ident,
            processor_id='wf',
        )
        assert result == 'answer'
    assert seen[0]['_activity_config'] == enabled
    assert seen[0]['_activity_config'] is not enabled
    assert seen[1]['_activity_config'] == {}
    assert not hasattr(runtime, 'activity_config')
    if has_target:
        runtime.notice_sender.assert_awaited_once()
        sent = str(runtime.notice_sender.call_args.args[0])
        assert not runtime.replies
    elif test_mode:
        assert len(runtime.replies) == 1
        sent = str(runtime.replies[0])
    else:
        assert not runtime.replies
        language.assert_not_awaited()
        return
    assert sent == '🛠️ Agent 正在调用工具：workflow:enabled · MCP: Search'
    language.assert_awaited_once_with(ap, 'workspace-a')


async def test_agent_sender_failure_timeout_and_cancellation(monkeypatch):
    ap, query, _ = setup(monkeypatch, {})
    query._activity_config = {'activity-enabled': True}
    query._activity_notice_sender = AsyncMock(side_effect=OSError('offline'))
    await activity.notify_activity(ap, query, 'tool', 'search')
    ap.logger.debug.assert_called_once()
    ap.message_policy_mgr.for_query.assert_not_awaited()
    timeout = asyncio.timeout
    monkeypatch.setattr(activity.asyncio, 'timeout', lambda _: timeout(0.01))

    async def blocked(_):
        await asyncio.sleep(60)

    query._activity_notice_sender.side_effect = blocked
    await activity.notify_activity(ap, query, 'tool', 'search')
    assert ap.logger.debug.call_count == 2
    query._activity_notice_sender.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await activity.notify_activity(ap, query, 'tool', 'search')
    assert not query._activity_notice_lock.locked()


@pytest.mark.parametrize('value', [None, [], True, {'activity-enabled': 'true'}, {'activity-tool': 1}])
def test_invalid_agent_activity_settings_block_execution(value):
    graph = path(node('start'), node('agent', agent={'runner': {'id': 'plugin:a/b/c'}, 'activity': value}))
    assert any(item['field'] == 'agent.activity' and item['severity'] == 'error' for item in validate(graph))


@pytest.mark.parametrize('source', ['plugin', 'mcp'])
async def test_standalone_tool_has_no_agent_activity_override(source):
    from langbot.pkg.api.application.workflow_operations import bind

    runtime = WorkflowRuntime(ExecutionContext(instance_uuid='i', workspace_uuid='workspace', placement_generation=1))
    runtime.notice_sender = AsyncMock()
    item = {'name': 'lookup', 'source': source, 'source_id': 'catalog', 'source_name': 'Search catalog'}

    async def invoke(name, parameters, query, **kwargs):
        assert not activity.activity_enabled(query, 'tool')
        assert not hasattr(query, '_activity_config')
        assert kwargs['source_ref'] == {'source': source, 'source_id': 'catalog'}
        return 'found'

    app = SimpleNamespace(
        tool_mgr=SimpleNamespace(
            get_tool_catalog=AsyncMock(return_value=[item]),
            execute_func_call=AsyncMock(side_effect=invoke),
        )
    )
    bind(app, runtime)
    result = await runtime.api('call_tool', {'tool_name': 'lookup', 'source': source, 'source_id': 'catalog'}, {})
    assert result == {'result': 'found'}
    runtime.notice_sender.assert_not_awaited()
