"""Host-owned sandbox lifetimes and the workflow boundaries that carry them."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
from langbot_plugin.box.errors import BoxValidationError

from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.authz import PermissionDeniedError
from langbot.pkg.api.http.service import workflow_builder
from langbot.pkg.api.http.service.workflow import WorkflowService, initial_graph
from langbot.pkg.workflow import agents, operations
from langbot.pkg.workflow.entities import MessageContext
from langbot.pkg.workflow.graph import validate
from langbot.pkg.workflow.runtime import WorkflowRuntime
from tests.unit_tests.workflow.test_service import request_context


def test_only_the_originating_execution_owns_a_temporary_sandbox():
    context = ExecutionContext('instance', 'workspace', 1)
    parent = WorkflowRuntime(context, session_id='same-chat')
    assert parent.prepare_sandbox('workspace', 'off', share=False) is None
    assert parent.sandbox_scope is None
    owned = parent.prepare_sandbox('workspace', 'first', share=True)
    assert owned is parent.sandbox_scope and owned.receipt is None
    parent.run_id = 'first'
    child = WorkflowRuntime(context, sandbox_scope=owned)
    assert child.prepare_sandbox('workspace', 'child', share=True) is None
    assert child.sandbox_scope is owned
    with pytest.raises(BoxValidationError, match='Workspace'):
        child.prepare_sandbox('foreign', 'child', share=False)
    assert parent.prepare_sandbox('workspace', 'second', share=True).scope != owned.scope
    parent.prepare_sandbox('workspace', 'third', share=False)
    assert parent.sandbox_scope is None


@pytest.mark.parametrize('share', [True, False])
async def test_schedule_inherits_across_nested_message_workflows(share):
    context = ExecutionContext('instance', 'workspace', 1)
    key = 'scheduled-' + 'a' * 64
    parent = WorkflowRuntime(context, session_id='schedule:t', sandbox_scope=key)
    assert parent.prepare_sandbox('workspace', 'parent', share=share) is None
    assert parent.sandbox_scope.scope == key
    service = WorkflowService(SimpleNamespace())

    async def execute(ctx, target, *, runtime, message_context, session_id, trigger_type):
        assert ctx is context and target == 'child' and trigger_type == 'workflow'
        assert runtime.depth == 1 and session_id == 'schedule:t'
        assert message_context.message_content == 'input'
        assert runtime.prepare_sandbox('workspace', 'child', share=False) is None
        assert runtime.sandbox_scope is parent.sandbox_scope
        await runtime.reply(MessageChain([Plain(text='result')]))

    service.execute_workflow = execute
    message = MessageContext(message_id='msg', message_content='start', sender_id='schedule:t')
    call = service._shared_workflow_caller(parent, message)
    assert await call('workflow', 'child', 'input', False) == {'text': 'result'}
    assert not parent.replies
    await call('workflow', 'child', 'input', True)
    assert len(parent.replies) == 1 and message.message_content == 'start'


@pytest.mark.parametrize('share', [True, False])
async def test_inline_saved_agent_and_code_use_the_same_host_context(share):
    context = ExecutionContext('instance', 'workspace', 1)
    runtime = WorkflowRuntime(context, test=True, workflow_uuid='flow')
    owned = runtime.prepare_sandbox('workspace', 'execution', share=share)
    seen = []

    async def run(envelope, binding, *, adapter_context):
        assert '_sandbox_scope' not in envelope.data
        seen.append(adapter_context)
        yield SimpleNamespace(content='ok')

    config = {'runner': {'id': 'plugin:a/b/c'}, 'runner_config': {'plugin:a/b/c': {}}}
    execute = AsyncMock(return_value=SimpleNamespace(ok=True, stdout='{"result": 1}'))
    app = SimpleNamespace(
        agent_run_orchestrator=SimpleNamespace(run=run),
        agent_service=SimpleNamespace(get_agent=AsyncMock(return_value={'kind': 'agent', 'config': config})),
        box_service=SimpleNamespace(available=True, execute_in_context=execute),
    )
    message = {'text': 'input', '_sandbox_scope': 'untrusted'}
    await agents.run_agent(
        app,
        runtime,
        message,
        config=config,
        text='question',
        deliver=False,
        use_history=False,
        step_id='inline',
        processor_id=None,
    )
    await agents.run_processor(
        app,
        SimpleNamespace(runtime=runtime, message=message, workflow_uuid='flow'),
        SimpleNamespace(target_type='agent', target_uuid='saved', text='question', deliver=False, step_id='call'),
    )
    assert await operations.code({'code': 'return {}'}, app, runtime) == {'result': 1}
    assert len(seen) == 2
    if share:
        assert all(adapter['_sandbox_scope'] is owned for adapter in seen)
        assert execute.await_args.kwargs['shared_sandbox'] is owned
    else:
        assert all('_sandbox_scope' not in adapter for adapter in seen)
        assert execute.await_args.kwargs == {'ephemeral': True}


async def test_editing_preserves_setting_and_enabling_checks_runtime_permission():
    service = WorkflowService(SimpleNamespace())
    editor = request_context(permissions=frozenset({'resource.manage'}))
    graph = {**initial_graph(), 'share_sandbox': True}
    with pytest.raises(PermissionDeniedError):
        service.check_grants(editor, initial_graph(), graph)
    service.check_grants(request_context(), None, graph)
    service.check_grants(editor, graph, graph)
    malformed = {**graph, 'share_sandbox': 'true'}
    with pytest.raises(ValueError, match='boolean'):
        service.check_grants(request_context(), graph, malformed)
    assert any(issue.get('field') == 'share_sandbox' for issue in validate(malformed))
    stored = {'uuid': 'wf', 'name': 'flow', 'graph': graph}
    assert (await workflow_builder.compact_graph(None, editor, stored))['share_sandbox'] is True
    assert (await workflow_builder.merge(None, editor, {}, stored))['share_sandbox'] is True
    assert (await workflow_builder.merge(None, editor, {'share_sandbox': False}, stored))['share_sandbox'] is False
