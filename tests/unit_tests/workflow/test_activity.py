"""Workflow steps ignore retired activity settings and preserve answers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.pipeline import activity
from langbot.pkg.workflow.agents import run_agent
from langbot.pkg.workflow.graph import validate
from langbot.pkg.workflow.runtime import WorkflowRuntime
from tests.unit_tests.workflow.test_flow import node, path


@pytest.mark.parametrize('test_mode', [True, False])
@pytest.mark.parametrize('deliver', [True, False])
async def test_agent_ignores_legacy_activity_without_changing_answers(monkeypatch, test_mode, deliver):
    ap = SimpleNamespace()

    async def unexpected_notice(*args, **kwargs):
        pytest.fail('A workflow without Chat notices must not resolve a notice language')

    monkeypatch.setattr(activity, 'get_workspace_language', unexpected_notice)
    runtime = WorkflowRuntime(
        ExecutionContext(instance_uuid='i', workspace_uuid='workspace-a', placement_generation=1), test=test_mode
    )

    async def run(envelope, binding, *, adapter_context):
        assert binding.processor_type == 'agent'
        assert not any(key.startswith('_activity_') for key in adapter_context)
        query = SimpleNamespace(**adapter_context, pipeline_config=None)
        assert not activity.activity_enabled(query, 'tool')
        assert not activity.activity_enabled(query, 'knowledge')
        await activity.notify_activity(ap, query, 'tool', 'search')
        await activity.notify_activity(ap, query, 'knowledge', 'Docs')
        yield SimpleNamespace(content='answer')

    ap.agent_run_orchestrator = SimpleNamespace(run=run)
    result = await run_agent(
        ap,
        runtime,
        {},
        config={
            'runner': {'id': 'plugin:a/b/c'},
            'runner_config': {'plugin:a/b/c': {}},
            'activity': {'activity-enabled': True},
        },
        text='question',
        deliver=deliver,
        use_history=False,
        step_id='agent',
        processor_id='wf',
    )
    assert result == 'answer'
    assert [str(chain) for chain in runtime.replies] == (['answer'] if deliver else [])
    assert not hasattr(runtime, 'notice_sender')


@pytest.mark.parametrize('value', [None, [], True, {'activity-enabled': True}, {'activity-enabled': 'true'}])
def test_legacy_agent_activity_no_longer_affects_validation(value):
    graph = path(node('start'), node('agent', agent={'runner': {'id': 'plugin:a/b/c'}, 'activity': value}))
    assert not any(item['field'] == 'agent.activity' for item in validate(graph))


@pytest.mark.parametrize('source', ['plugin', 'mcp'])
async def test_standalone_tool_has_no_agent_activity_override(source):
    from langbot.pkg.api.application.workflow_operations import bind

    runtime = WorkflowRuntime(ExecutionContext(instance_uuid='i', workspace_uuid='workspace', placement_generation=1))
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
    assert not hasattr(runtime, 'notice_sender')
