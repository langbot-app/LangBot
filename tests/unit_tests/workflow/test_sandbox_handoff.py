"""Terminal handoffs carry host-owned state, never an event or task input field."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.box.errors import BoxValidationError

from langbot.pkg.api.http.service.agent import AgentService
from langbot.pkg.api.http.service.workflow_run import run_workflow
from langbot.pkg.entity.shared_sandbox import SharedSandbox
from tests.unit_tests.platform.test_botmgr_execution_trace import message_received_event
from tests.unit_tests.platform.test_workflow_routing import workflow_bot
from tests.unit_tests.workflow.test_service import request_context


def install_agent(app):
    calls = []

    async def run(event, binding, *, adapter_context):
        calls.append((event, binding, adapter_context))
        yield SimpleNamespace(content='answer', role='assistant')

    app.agent_service = AgentService(app)
    app.agent_service.get_agent = AsyncMock(
        return_value={
            'kind': 'agent',
            'uuid': 'agent',
            'supported_event_patterns': ['*'],
            'config': {
                'runner': {'id': 'plugin:test/runner/default'},
                'runner_config': {'plugin:test/runner/default': {}},
                'allowed_tools': ['read'],
            },
        }
    )
    app.agent_run_orchestrator = SimpleNamespace(run=run, try_claim_steering_from_event=AsyncMock(return_value=False))
    return calls


@pytest.mark.parametrize('owner', ['workflow-1', 'child', None])
async def test_bot_nested_call_then_handoff_keeps_the_actual_caller_scope_and_depth(owner):
    bot, binding = workflow_bot({'uuid': 'workflow-1'})
    bot.adapter.get_supported_apis = lambda: []
    bot._record_event_route_trace.side_effect = lambda **data: data
    calls = install_agent(bot.ap)
    runtimes = {}

    async def execute(context, target, *, runtime, **kwargs):
        runtime.prepare_sandbox(context.workspace_uuid, target, share=target == owner)
        runtime.run_id = target
        runtimes[target] = runtime
        if target == 'workflow-1':
            await runtime.call('workflow', 'child', 'question', False)
        elif target == 'child':
            await runtime.call('workflow', 'nested', 'more', False)
        elif target == 'nested':
            await runtime.dispatch({'target_type': 'workflow', 'target_uuid': 'last'})
        else:
            await runtime.dispatch({'target_type': 'agent', 'target_uuid': 'agent'})

    bot.ap.workflow_service.execute_workflow.side_effect = execute
    event = message_received_event()
    object.__setattr__(event, '_workflow_depth', 7)
    object.__setattr__(event, '_sandbox_scope', 'untrusted')
    await bot._dispatch_eba_event_to_processor(event, bot.adapter, binding)
    assert [runtime.depth for runtime in runtimes.values()] == [0, 1, 2, 3]
    expected = runtimes[owner].sandbox_scope if owner else None
    assert (expected is not None) == bool(owner)
    assert runtimes['last'].sandbox_scope is expected
    if owner == 'child':
        assert runtimes['workflow-1'].sandbox_scope is None
    [(envelope, selected, adapter)] = calls
    assert adapter.get('_sandbox_scope') is expected
    assert selected.resource_policy.allowed_tool_names == ['read']
    assert '_sandbox_scope' not in envelope.data
    assert bot.ap.agent_run_orchestrator.try_claim_steering_from_event.await_count == int(owner is None)


async def test_manual_handoff_keeps_host_sandbox_outside_debug_input():
    app = SimpleNamespace(
        runner_registry=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(usages=['agent'], config_schema=[])))
    )
    calls = install_agent(app)
    context = request_context()
    shared = SharedSandbox.for_workflow(context.workspace_uuid, 'manual')

    async def execute(execution_context, target, *, runtime, **kwargs):
        if target == 'start':
            assert runtime.sandbox_scope is None
            runtime.sandbox_scope = shared
            await runtime.dispatch({'target_type': 'workflow', 'target_uuid': 'child'})
        else:
            assert runtime.depth == 1 and runtime.sandbox_scope is shared
            await runtime.dispatch({'target_type': 'agent', 'target_uuid': 'agent', 'text': 'replacement'})
        return target, runtime

    app.workflow_service = SimpleNamespace(
        execute_workflow=execute, get_execution=AsyncMock(return_value={'steps': []})
    )
    payload = {'_sandbox_scope': shared.scope, 'shared_sandbox': shared.scope}
    result = await run_workflow(app, context, 'start', 'message', payload=payload)
    assert result['replies'] == ['answer']
    [(event, binding, adapter)] = calls
    assert event.input.to_text() == 'replacement'
    assert binding.resource_policy.allowed_tool_names == ['read']
    assert adapter['_sandbox_scope'] is shared
    assert shared.scope not in str(result)
    await app.agent_service.debug_agent(context, 'agent', {'text': 'debug', **payload, 'data': payload})
    assert '_sandbox_scope' not in calls[-1][2]
    with pytest.raises(BoxValidationError):
        await app.agent_service.run_debug_event(request_context('other'), 'agent', {}, shared_sandbox=shared)
    assert len(calls) == 2
