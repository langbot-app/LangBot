"""Check the model-facing transcript across local MCP and ordinary tool calls."""

import asyncio
import json
from types import SimpleNamespace

from hypothesis import example, given, strategies as st
from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, Message, ToolCall
from mcp import types
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401  -- initialize Core before the MCP loader
from langbot.pkg.plugin.handler import _serialize_plugin_api_result
from langbot.pkg.provider.tools.loaders.mcp import MCPLoader
from pkg.agent_core import AgentLoop, AgentLoopEventType, LangBotModelAdapter, LangBotToolExecutor
from tests.unit_tests.provider.test_mcp_resources import _app, _connected_session, _query, _register_session
from tests.daily.semantic import semantic_examples

pytestmark = pytest.mark.daily_semantic


def _call(index, name):
    return ToolCall(
        id=f'call-{index}',
        type='function',
        function=FunctionCall(name=name, arguments=json.dumps({'index': index})),
    )


def _tool_messages(messages):
    return [(m.tool_call_id, m.content) for m in messages if m.role == 'tool']


async def _deliver(calls, call_tool):
    requests = []

    async def invoke(*, messages, **kwargs):
        requests.append(_tool_messages(messages))
        if len(requests) == 1:
            return Message(role='assistant', content='', tool_calls=calls)
        return Message(role='assistant', content='done')

    api = SimpleNamespace(invoke_llm_with_usage=invoke, call_tool=call_tool)
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, {call.function.name for call in calls}),
        model_ids=['local'],
        messages=[Message(role='user', content='Track the parcels')],
        tools=[],
        streaming=False,
        max_tool_iterations=2,
    )
    events = [event async for event in loop.run()]
    assert events[-1].type == AgentLoopEventType.AGENT_END, events[-1].error
    transcript = _tool_messages(events[-1].messages)
    assert [key for key, _ in transcript] == [call.id for call in calls]
    assert requests[0] == []
    if len(requests) > 1:
        assert requests[1:] == [transcript]
    return len(requests), transcript


words = st.text(alphabet=' ab123🚚西安"\\\n', max_size=20)
values = st.one_of(st.none(), st.booleans(), st.integers(-100, 100), words)


@pytest.mark.contract('semantic_mcp_delivery')
@semantic_examples
@given(
    mode=st.sampled_from(['structured', 'dual', 'text', 'empty']),
    payload=st.dictionaries(words, st.lists(values, max_size=4), max_size=4),
    summary=words,
)
@example(mode='structured', payload={'inventory': [0, False, None, '西安']}, summary='')
@example(mode='structured', payload={}, summary='')
async def test_mcp_result_reaches_the_next_model_request_once(mode, payload, summary):
    server = Server('local-parcels')
    requests = []
    text = 'Parcel ' + summary

    @server.list_tools()
    async def tools():
        schema = {'type': 'object', 'properties': {'index': {'type': 'integer'}}}
        return [types.Tool(name='lookup', description='Lookup', inputSchema=schema)]

    @server.call_tool()
    async def lookup(name, arguments):
        requests.append((name, arguments))
        blocks = [types.TextContent(type='text', text=text)] if mode in ('text', 'dual') else []
        return types.CallToolResult(
            content=blocks, structuredContent=payload if mode in ('structured', 'dual') else None
        )

    async with create_connected_server_and_client_session(server) as client:
        loader = MCPLoader(_app())
        session = _connected_session()
        session.session = client
        await session.refresh()
        _register_session(loader, session)

        async def call_tool(tool_name, parameters):
            result = await loader.invoke_tool(tool_name, parameters, _query(), source_id='srv-1')
            return _serialize_plugin_api_result(result)

        turns, [(_, content)] = await _deliver([_call(0, 'lookup')], call_tool)

    assert requests == [('lookup', {'index': 0})]
    assert turns == 2
    if mode == 'structured':
        # Compare JSON types too: Python considers False and 0 equal.
        assert json.dumps(json.loads(content), sort_keys=True) == json.dumps(payload, sort_keys=True)
    elif mode == 'empty':
        assert json.loads(content) == []
    else:
        assert content == text


@pytest.mark.contract('semantic_parallel_delivery')
@semantic_examples
@given(names=st.lists(st.sampled_from(['locate', 'quote', 'dispatch']), min_size=2, max_size=6), data=st.data())
async def test_parallel_call_ids_keep_source_order_even_with_partial_failures(names, data):
    order = data.draw(st.permutations(range(len(names))), label='completion order')
    failed = data.draw(st.sets(st.integers(0, len(names) - 1), max_size=len(names) - 1), label='failed calls')
    # Release one task at a time without depending on scheduler timing.
    gates = [asyncio.Event() for _ in names]
    gates[order[0]].set()
    completed = []

    async def call_tool(tool_name, parameters):
        i = parameters['index']
        await asyncio.wait_for(gates[i].wait(), timeout=5)
        completed.append(i)
        if len(completed) < len(order):
            gates[order[len(completed)]].set()
        if i in failed:
            raise RuntimeError(f'unavailable parcel {i}')
        return {'operation': tool_name, 'parcel': i}

    turns, transcript = await _deliver([_call(i, name) for i, name in enumerate(names)], call_tool)
    assert turns == 2 and completed == list(order)
    for i, (_, content) in enumerate(transcript):
        if i in failed:
            assert f'unavailable parcel {i}' in content
        else:
            assert json.loads(content) == {'operation': names[i], 'parcel': i}


@pytest.mark.contract('semantic_tool_termination')
@semantic_examples
@given(flags=st.lists(st.booleans(), min_size=1, max_size=6), label=words)
@example(flags=[False, True], label='nested')
@example(flags=[True, True], label='nested')
async def test_only_a_fully_terminating_batch_suppresses_the_follow_up(flags, label):
    async def call_tool(tool_name, parameters):
        i = parameters['index']
        return {'terminate': flags[i], 'parcel': i, 'details': {'terminate': label}}

    calls = [_call(i, 'dispatch') for i in range(len(flags))]
    turns, transcript = await _deliver(calls, call_tool)
    assert turns == (1 if all(flags) else 2)
    for i, (_, content) in enumerate(transcript):
        assert json.loads(content) == {'parcel': i, 'details': {'terminate': label}}
