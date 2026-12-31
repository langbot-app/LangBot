"""Exercise the official runner with a model grant and a full sandbox node."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.api.entities.builtin.runner import RunnerContext
from langbot_plugin.api.entities.builtin.runner.box import BoxStatus
from pkg.agent_core import AgentLoopEventType
from pkg.run_assembly import AgentRunAssembler

from tests.e2e.utils.local_agent import scripted_tool_call

pytestmark = pytest.mark.daily_semantic


@pytest.mark.contract('semantic_model_attachments')
@pytest.mark.parametrize('elapsed', [0, 3601])
@pytest.mark.parametrize('action', ['text', 'ignore', 'read', 'denied', 'exec'])
async def test_attachment_read_is_independent_of_sandbox_capacity(action, elapsed, monkeypatch):
    import time

    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    reader = 'langbot_read_input_attachment'
    image = 'data:image/png;base64,cGl4ZWw='
    granted = action != 'denied'
    ctx = RunnerContext.model_validate(
        {
            'run_id': f'run-{action}-{elapsed}',
            'trigger': {'type': 'message.received'},
            'event': {'event_id': 'evt', 'event_type': 'message.received', 'source': 'pipeline_adapter'},
            'input': {
                'text': 'Inspect this',
                'attachments': [] if action == 'text' else [{'type': 'image', 'ref': 'att-1'}],
            },
            'delivery': {'surface': 'pipeline', 'supports_streaming': False},
            'resources': {
                'models': [{'model_id': 'm'}],
                'tools': []
                if not granted
                else [{'tool_name': 'exec', 'description': 'execute', 'parameters': {'type': 'object'}}],
            },
            'context': {
                'conversation_id': 'conversation',
                'available_apis': {'box': True, 'input_attachments': granted},
            },
            'runtime': {},
            'config': {'model': {'primary': 'm'}, 'box-enabled': True},
        }
    )
    assert 'abilities' not in ctx.resources.models[0].model_dump()
    final = Message(role='assistant', content='ok')
    responses = [final]
    if action in ('read', 'exec'):
        call = scripted_tool_call(reader if action == 'read' else 'exec')
        call.tool_calls[0].function.arguments = '{"ref":"att-1"}' if action == 'read' else '{"command":"true"}'
        responses.insert(0, call)
    api = SimpleNamespace(
        ctx=ctx,
        get_allowed_models=lambda: ctx.resources.models,
        get_allowed_tools=lambda: ctx.resources.tools,
        get_allowed_knowledge_bases=lambda: [],
        get_allowed_skills=lambda: [],
        state_get=AsyncMock(return_value={'value': None}),
        count_tokens=AsyncMock(return_value=100),
        invoke_llm_with_usage=AsyncMock(),
        read_input_attachment_content=AsyncMock(return_value=[{'type': 'image_base64', 'image_base64': image}]),
        get_box_status=AsyncMock(return_value=BoxStatus(enabled=True, available=False, reason='node quota full')),
        acquire_box=AsyncMock(),
        call_tool=AsyncMock(),
    )
    # Resend to the same conversation and full node immediately or after the idle TTL.
    # Each submission gets fresh run-scoped grants and a distinct event.
    for turn in range(2):
        if turn:
            now += elapsed
        current = ctx.model_copy(deep=True)
        current.run_id = f'{ctx.run_id}-{turn}'
        current.event.event_id = f'evt-{turn}'
        api.ctx = current
        current._api = api
        api.invoke_llm_with_usage.reset_mock()
        api.invoke_llm_with_usage.side_effect = [item.model_copy(deep=True) for item in responses]
        api.get_box_status.reset_mock()
        api.read_input_attachment_content.reset_mock()
        loop = await AgentRunAssembler(api, current).assemble()
        events = [event async for event in loop.run()]
        assert events[-1].type == AgentLoopEventType.AGENT_END, events[-1]
        calls = api.invoke_llm_with_usage.await_args_list
        assert len(calls) == len(responses)
        names = {tool.name for tool in calls[0].kwargs['funcs']}
        assert (reader in names) == (granted and action != 'text')
        assert ('exec' in names) == granted
        assert image not in str(calls[0].kwargs['messages'])
        assert api.read_input_attachment_content.await_count == int(action == 'read')
        assert api.get_box_status.await_count == int(action == 'exec')
        api.acquire_box.assert_not_awaited()
        api.call_tool.assert_not_awaited()
        if action == 'read':
            assert image in str(calls[1].kwargs['messages'])
        if action == 'exec':
            assert 'node quota full' in str(calls[1].kwargs['messages'])
