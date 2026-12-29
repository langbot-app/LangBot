"""Compare LocalAgent's streamed display, committed history and usage to synthetic turns."""

from itertools import pairwise
from types import SimpleNamespace

from hypothesis import example, given, strategies as st
from langbot_plugin.api.entities.builtin.provider.message import (
    ContentElement,
    FunctionCall,
    Message,
    MessageChunk,
    ToolCall,
)
import pytest

from pkg.agent_core import AgentLoop, AgentLoopEventType, LangBotModelAdapter, LangBotToolExecutor
from tests.daily.semantic import semantic_examples

pytestmark = pytest.mark.daily_semantic

fragment = st.text(alphabet=' ab12\t\n车🚚\u200d\u0301', max_size=10)
pieces = st.lists(fragment, min_size=1, max_size=8)
turns = st.lists(st.tuples(pieces, st.integers(0, 1000)), min_size=2, max_size=5)


async def _run(api, *, streaming=True):
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, {'lookup'}),
        model_ids=['local', 'backup'],
        messages=[Message(role='user', content='Track my order')],
        tools=[],
        streaming=streaming,
        max_tool_iterations=5,
    )
    return [event async for event in loop.run()]


def _updates(events):
    return [event.chunk.content for event in events if event.type == AgentLoopEventType.MESSAGE_UPDATE]


def _assistant_ends(events):
    return [e for e in events if e.type == AgentLoopEventType.MESSAGE_END and e.message.role == 'assistant']


@pytest.mark.contract('semantic_stream_equivalence')
@semantic_examples
@given(parts=pieces, blocks=st.booleans(), separate_stop=st.booleans(), trailing_usage=st.booleans())
@example(parts=['\t', '', '车', '🚚', '\n'], blocks=True, separate_stop=True, trailing_usage=True)
@example(parts=[''], blocks=False, separate_stop=False, trailing_usage=False)
async def test_stream_partition_preserves_the_complete_answer(parts, blocks, separate_stop, trailing_usage):
    # Keep a visible answer even when all generated pieces are whitespace.
    parts = [*parts[:-1], parts[-1] + '。']
    answer = ''.join(parts)
    usage = {'total_tokens': 17}

    async def invoke(**kwargs):
        return {'message': Message(role='assistant', content=answer), 'usage': usage}

    async def stream(**kwargs):
        frames = parts + ([''] if separate_stop else [])
        for index, part in enumerate(frames):
            content = [ContentElement.from_text(char) for char in part] if blocks else part
            final = index == len(frames) - 1
            frame = {'chunk': MessageChunk(role='assistant', content=content, is_final=final)}
            if final and not trailing_usage:
                frame['usage'] = usage
            yield frame
        if trailing_usage:
            yield {'usage': usage}

    api = SimpleNamespace(invoke_llm_stream_events=stream, invoke_llm_with_usage=invoke)
    streamed = await _run(api)
    whole = await _run(api, streaming=False)
    for events in (streamed, whole):
        assert events[-1].type == AgentLoopEventType.AGENT_END, events[-1].error
        assert [e.message.content for e in _assistant_ends(events)] == [answer]
        assert events[-1].messages[-1].content == answer
        assert events[-1].usage['turns'] == [usage]
    assert streamed[-1].usage == whole[-1].usage
    # Coalescing may skip intermediate frames but must never repeat or retract a snapshot.
    snapshots = _updates(streamed)
    assert snapshots[-1] == answer
    assert all(right.startswith(left) and left != right for left, right in pairwise(snapshots))


async def _tool_rounds(rounds, *, truncate=False):
    requests = []
    executed = []

    async def stream(*, messages, llm_model_uuid, **kwargs):
        index = len(requests)
        requests.append((llm_model_uuid, [m.content for m in messages if m.role == 'assistant']))
        parts, tokens = rounds[index]
        for text in ['查', *parts]:
            yield MessageChunk(role='assistant', content=text, is_final=False)
        last = index == len(rounds) - 1
        if last and truncate:
            # A usage frame does not complete an interrupted response.
            yield {'usage': {'total_tokens': tokens}}
            return
        call = ToolCall(id=f'id-{index}', type='function', function=FunctionCall(name='lookup', arguments='{}'))
        yield MessageChunk(role='assistant', content='', tool_calls=None if last else [call], is_final=True)
        yield {'usage': {'total_tokens': tokens}}

    async def call_tool(tool_name, parameters):
        executed.append(tool_name)
        return 'ok'

    events = await _run(SimpleNamespace(invoke_llm_stream_events=stream, call_tool=call_tool))
    replies = ['查' + ''.join(parts) for parts, _ in rounds]
    assert requests == [('local', replies[:i]) for i in range(len(rounds))]
    assert executed == ['lookup'] * (len(rounds) - 1)
    return events, replies


@pytest.mark.contract('semantic_stream_history')
@semantic_examples
@given(rounds=turns)
@example(rounds=[(['车'], 0), (['车'], 3), (['🚚', '\n'], 2)])
async def test_display_accumulates_across_tools_but_history_keeps_separate_turns(rounds):
    events, replies = await _tool_rounds(rounds)
    assert events[-1].type == AgentLoopEventType.AGENT_END, events[-1].error
    assert [m.content for m in events[-1].messages if m.role == 'assistant'] == replies
    completed = _assistant_ends(events)
    assert [e.message.content for e in completed] == replies
    usage = [{'total_tokens': tokens} for _, tokens in rounds]
    for i, event in enumerate(completed, start=1):
        assert event.usage['turns'] == usage[:i]
        assert event.usage['total_tokens'] == sum(item['total_tokens'] for item in usage[:i])
    assert events[-1].usage == completed[-1].usage
    assert _updates(events)[-1] == ''.join(replies)


@pytest.mark.contract('semantic_stream_truncation')
@semantic_examples
@given(rounds=turns)
@example(rounds=[([''], 4), (['\n', '🚚'], 99)])
async def test_usage_without_a_final_frame_cannot_commit_a_partial_follow_up(rounds):
    events, replies = await _tool_rounds(rounds, truncate=True)
    failure = events[-1]
    assert failure.type == AgentLoopEventType.RUN_FAILED
    assert failure.code == 'runner.llm_error' and not failure.retryable
    assert failure.usage['turns'] == [{'total_tokens': tokens} for _, tokens in rounds[:-1]]
    assert [e.message.content for e in _assistant_ends(events)] == replies[:-1]
    assert all(e.type != AgentLoopEventType.AGENT_END for e in events)
    assert _updates(events)[-1].startswith(''.join(replies[:-1]) + '查')
