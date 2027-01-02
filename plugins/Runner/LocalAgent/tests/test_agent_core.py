"""Tests for the LangBot-native agent core loop."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import (
    ContentElement,
    FunctionCall,
    Message,
    MessageChunk,
    ToolCall,
)
from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIError, AgentAPIException
from langbot_plugin.api.entities.builtin.runner.steering import SteeringPullResult
from langbot_plugin.api.proxies.runner import PermissionDeniedError

from pkg.agent_core import (
    AgentLoop,
    AgentLoopEventType,
    AgentLoopHooks,
    LangBotContextHooks,
    LangBotModelAdapter,
    LangBotToolExecutor,
    ModelTurnEvent,
    ModelTurnResult,
    ToolCallRequest,
    ToolExecutionMode,
)
from pkg.agent_core.langbot import LangBotSteeringPuller
from pkg.context_pipeline import ContextBudget, ContextCompactor
from pkg.model_calling import ModelCallError, StreamingModelCaller


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_multimodal_tool_content_reaches_model_without_entering_history(streaming):
    payload = "data:image/png;base64,cHJpdmF0ZS1pbWFnZS1ieXRlcw=="

    class FakeAPI:
        def __init__(self):
            self.calls = []
            self.call_tool = AsyncMock(
                return_value=[
                    {"type": "text", "text": '{"artifact_id":"art_test","mime_type":"image/png"}'},
                    {"type": "image_base64", "image_base64": payload},
                ]
            )

        def response(self, messages):
            self.calls.append([message.model_copy(deep=True) for message in messages])
            if len(self.calls) == 1:
                return Message(
                    role="assistant",
                    content="Reading",
                    tool_calls=[
                        ToolCall(
                            id="read-1",
                            type="function",
                            function=FunctionCall(name="read_input_attachment_content", arguments="{}"),
                        )
                    ],
                )
            media = messages[-1]
            assert media.role == "user" and media.content[0].image_base64 == payload
            assert messages[-2].role == "tool" and payload not in messages[-2].content
            return Message(role="assistant", content="The image has been inspected")

        async def invoke_llm_with_usage(self, *args, **kwargs):
            return self.response(kwargs["messages"])

        def invoke_llm_stream_events(self, *args, **kwargs):
            response = self.response(kwargs["messages"])

            async def stream():
                yield MessageChunk(
                    role="assistant", content=response.content, tool_calls=response.tool_calls, is_final=True
                )

            return stream()

    api = FakeAPI()
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, {"read_input_attachment_content"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Inspect my image")],
        tools=[],
        streaming=streaming,
        max_tool_iterations=2,
    )
    events = [event async for event in loop.run()]
    assert len(api.calls) == 2
    assert events[-1].type == AgentLoopEventType.AGENT_END
    assert payload not in json.dumps([message.model_dump() for message in loop.messages])
    for event in events:
        if event.message is not None:
            assert payload not in event.message.model_dump_json()
        assert payload not in json.dumps(event.result)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "window, overflow, fits", [(13, False, False), (14, False, True), (18, True, False), (20, True, True)]
)
async def test_multimodal_tool_batch_stays_with_its_request_during_compaction(streaming, window, overflow, fits):
    payload = "data:image/png;base64,aW1hZ2U="
    names = ("save_note", "read_input_attachment_content")
    calls = []

    class Counter:
        async def count(self, messages):
            # The instruction, assistant and two receipts cost one each. The image costs ten.
            return sum(10 if isinstance(m.content, list) else 1 for m in messages)

    async def call_tool(tool_name, parameters):
        if tool_name == "save_note":
            return "done"
        return [{"type": "text", "text": "inspection"}, {"type": "image_base64", "image_base64": payload}]

    async def invoke(*, messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return Message(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(id=key, type="function", function=FunctionCall(name=name, arguments="{}"))
                    for key, name in zip(("a", "b"), names, strict=True)
                ],
            )
        if overflow and len(calls) == 2:
            raise ModelCallError("context length exceeded", code="context_overflow")
        return Message(role="assistant", content="OK")

    async def stream(**kwargs):
        reply = await invoke(**kwargs)
        yield MessageChunk(role="assistant", content=reply.content, tool_calls=reply.tool_calls, is_final=True)

    api = SimpleNamespace(
        invoke_llm_with_usage=invoke, invoke_llm_stream_events=stream, call_tool=AsyncMock(side_effect=call_tool)
    )
    budget = ContextBudget(window_tokens=window, reserve_tokens=0, summary_tokens=0)
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, set(names)),
        model_ids=["model-1"],
        messages=[
            Message(role="user", content="old"),
            Message(role="assistant", content="previous reply"),
            Message(role="user", content="save and inspect"),
        ],
        tools=[],
        streaming=streaming,
        max_tool_iterations=2,
        hooks=LangBotContextHooks(ContextCompactor(budget, token_counter=Counter())),
    )

    events = await _collect_events(loop)

    assert api.call_tool.await_count == 2
    assert events[-1].type == (AgentLoopEventType.AGENT_END if fits else AgentLoopEventType.RUN_FAILED)
    assert len(calls) == 1 + int(overflow) + int(fits)
    if not fits:
        assert ("context length exceeded" if overflow else "cannot fit the complete tool follow-up") in events[-1].error
    for request in calls[1:]:
        user, assistant, save, read, media = request[-5:]
        assert user.content == "save and inspect"
        assert [call.id for call in assistant.tool_calls] == ["a", "b"]
        assert (save.tool_call_id, save.content) == ("a", "done")
        assert read.tool_call_id == "b" and "inspection" in read.content
        assert media.content[0].image_base64 == payload
    assert payload not in json.dumps([m.model_dump() for m in loop.messages])


async def _run_steered_batches(
    streaming,
    window,
    overflow,
    media_batch,
    *,
    instruction="inspect picture and save once",
    follow_up="check the date too",
    save_tokens=1,
):
    payload = "data:image/png;base64,aW1hZ2U="
    requests = []

    class Counter:
        async def count(self, messages):
            costs = {"saved": save_tokens}
            return sum(10 if isinstance(m.content, list) else costs.get(m.content, 1) for m in messages)

    def call(key, name):
        return ToolCall(id=key, type="function", function=FunctionCall(name=name, arguments="{}"))

    save_call = call("a", "save_note")
    read_call = call("b", "read_input_attachment_content")
    date_call = call("c", "get_date")
    if media_batch == 3:
        batches = [[save_call], [date_call], [read_call]]
    elif media_batch == 2:
        batches = [[save_call], [read_call, date_call]]
    else:
        batches = [[save_call, read_call], [date_call]]

    async def invoke(*, messages, **kwargs):
        requests.append(messages)
        if len(requests) <= len(batches):
            return Message(role="assistant", content="", tool_calls=batches[len(requests) - 1])
        if overflow and len(requests) == len(batches) + 1:
            raise ModelCallError("context length exceeded", code="context_overflow")
        return Message(role="assistant", content="OK")

    async def stream(**kwargs):
        reply = await invoke(**kwargs)
        yield MessageChunk(role="assistant", content=reply.content, tool_calls=reply.tool_calls, is_final=True)

    results = {
        "save_note": "saved",
        "read_input_attachment_content": "inspection",
        "get_date": "Friday",
    }
    if media_batch:
        results["read_input_attachment_content"] = [
            {"type": "text", "text": "inspection"},
            {"type": "image_base64", "image_base64": payload},
        ]
    steering = [{"items": [{"input": {"text": follow_up}}]}] + [{"items": []}] * len(batches)
    if media_batch is None:
        steering[1] = {"items": [{"input": {"text": "answer briefly"}}]}
    api = SimpleNamespace(
        ctx=_steering_context(),
        steering_pull=AsyncMock(side_effect=steering),
        invoke_llm_with_usage=invoke,
        invoke_llm_stream_events=stream,
        call_tool=AsyncMock(side_effect=lambda tool_name, parameters: results[tool_name]),
    )
    budget = ContextBudget(window_tokens=window, reserve_tokens=0, summary_tokens=0)
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, set(results)),
        model_ids=["model-1"],
        messages=[
            # A previous request may have ended with a terminating tool.
            Message(role="user", content="old"),
            Message(role="assistant", content="", tool_calls=[call("old", "get_date")]),
            Message(role="tool", tool_call_id="old", content="Thursday"),
            Message(role="user", content=instruction),
        ],
        tools=[],
        streaming=streaming,
        max_tool_iterations=len(batches),
        hooks=LangBotContextHooks(ContextCompactor(budget, token_counter=Counter()), LangBotSteeringPuller(api)),
    )

    events = await _collect_events(loop)

    assert api.call_tool.await_count == 3
    return events[-1], requests


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "window, overflow, media_batch, fits",
    [
        (15, False, 1, False),
        (17, False, 1, True),
        (21, True, 1, False),
        (23, True, 1, True),
        (15, False, 2, False),
        (17, False, 2, True),
        (15, False, 3, False),
        (16, False, 3, False),
        (17, False, 3, False),
        (18, False, 3, True),
        (23, True, 3, False),
        (24, True, 3, True),
        (5, False, None, True),
    ],
)
async def test_steering_between_tool_batches_keeps_the_media_source(streaming, window, overflow, media_batch, fits):
    end, requests = await _run_steered_batches(streaming, window, overflow, media_batch)
    assert end.type == (AgentLoopEventType.AGENT_END if fits else AgentLoopEventType.RUN_FAILED)
    assert len(requests) == (3 if media_batch == 3 else 2) + int(overflow) + int(fits)
    if media_batch == 3:
        # The plain-text date lookup still has the first batch before reading the image.
        user, _, saved, steering, _, date = requests[2][-6:]
        assert user.content == "inspect picture and save once"
        assert saved.content == "saved"
        assert steering.content == "check the date too"
        assert date.content == "Friday"
    if not fits:
        if overflow:
            assert "context length exceeded" in end.error
        elif media_batch == 3 and window == 17:
            assert "cannot fit the complete tool follow-up" in end.error
        else:
            assert "cannot fit all current tool results" in end.error
    elif media_batch is None:
        # With no persistent media the first batch can become history.
        steering, second, date, latest = requests[-1][-4:]
        assert latest.content == "answer briefly"
        assert steering.content == "check the date too"
        assert [c.id for c in second.tool_calls] == ["c"]
        assert (date.tool_call_id, date.content) == ("c", "Friday")
    else:
        if media_batch == 3:
            user, first, save, steering, second, date, third, read, media = requests[-1]
            assert [c.id for c in third.tool_calls] == ["b"]
        elif media_batch == 1:
            user, first, save, read, steering, second, date, media = requests[-1]
        else:
            user, first, save, steering, second, read, date, media = requests[-1]
        assert user.content == "inspect picture and save once"
        assert [c.id for c in first.tool_calls] == (["a", "b"] if media_batch == 1 else ["a"])
        assert (save.tool_call_id, save.content) == ("a", "saved")
        assert read.tool_call_id == "b" and "inspection" in read.content
        assert steering.content == "check the date too"
        assert [c.id for c in second.tool_calls] == (["b", "c"] if media_batch == 2 else ["c"])
        assert (date.tool_call_id, date.content) == ("c", "Friday")
        assert media.content[0].image_base64 == "data:image/png;base64,aW1hZ2U="


@pytest.mark.asyncio
async def test_first_media_after_text_compaction_only_protects_retained_batches():
    # The large text receipt fits with the steering input, but the date lookup
    # evicts the save batch before the first attachment is requested.
    end, requests = await _run_steered_batches(
        streaming=False,
        window=15,
        overflow=False,
        media_batch=3,
        instruction="save once",
        follow_up="check the date and inspect the picture",
        save_tokens=12,
    )
    assert end.type == AgentLoopEventType.AGENT_END
    assert len(requests) == 4
    assert requests[1][-2].content == "saved"
    assert [m.content for m in requests[2]] == ["check the date and inspect the picture", "", "Friday"]
    assert requests[3][:3] == requests[2]
    assert requests[3][-2].tool_call_id == "b"
    assert requests[3][-1].content[0].image_base64 == "data:image/png;base64,aW1hZ2U="


@pytest.mark.asyncio
async def test_pending_media_keeps_consecutive_tool_batches_but_not_a_previous_turn():
    from pkg.context_pipeline import ContextTokenCounterRequiredError

    class Counter:
        async def count(self, messages):
            return len(messages)

    current = [Message(role="user", content="save and inspect")]
    for key, name in (("a", "save_note"), ("b", "read_input_attachment_content")):
        call = ToolCall(id=key, type="function", function=FunctionCall(name=name, arguments="{}"))
        current.append(Message(role="assistant", content="", tool_calls=[call]))
        current.append(Message(role="tool", tool_call_id=key, content="done"))
    current.append(Message(role="user", content="check the date too"))
    current.append(Message(role="user", content=[ContentElement.from_image_base64("aW1hZ2U=")]))
    messages = [Message(role="assistant", content="previous reply"), *current]

    def compactor(window):
        budget = ContextBudget(window_tokens=window, reserve_tokens=0, summary_tokens=0)
        return ContextCompactor(budget, token_counter=Counter())

    # The second call produced the image, with steering after its receipt.
    fitted = await compactor(7).compact_messages_async(messages, protected_tool_batches=1)
    assert fitted.messages == current
    # An empty response before steering is removed by provider sanitization.
    with_empty_reply = [*messages[:-2], Message(role="assistant", content=""), *messages[-2:]]
    fitted = await compactor(7).compact_messages_async(with_empty_reply, protected_tool_batches=1)
    assert fitted.messages == current
    with pytest.raises(ContextTokenCounterRequiredError, match="tool"):
        await compactor(4).compact_messages_async(messages, protected_tool_batches=1)
    # A new image from a user can follow an already completed exchange in history.
    fresh = await compactor(1).compact_messages_async(messages)
    assert fresh.messages == [current[-1]]


async def _collect_events(loop: AgentLoop):
    return [event async for event in loop.run()]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_attachment_tokens_participate_in_budget_and_cannot_be_silently_dropped(streaming):
    payload = "data:image/png;base64,cHJpdmF0ZS1idWRnZXQ="

    class MediaCounter:
        def __init__(self):
            self.saw_media = False

        async def count(self, messages):
            media = sum(
                1
                for message in messages
                if isinstance(message.content, list)
                for item in message.content
                if item.type == "image_base64"
            )
            self.saw_media |= bool(media)
            return 80 * media + 2 * len(messages)

    class NeverModel:
        async def invoke_turn(self, **kwargs):
            raise AssertionError("A model must not run after its unread image was removed to fit the budget")

        async def stream_turn(self, **kwargs):
            raise AssertionError("A model must not run after its unread image was removed to fit the budget")
            yield

    counter = MediaCounter()
    loop = AgentLoop(
        model_adapter=NeverModel(),
        tool_executor=LangBotToolExecutor(AsyncMock(), set()),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Inspect this image")],
        tools=[],
        streaming=streaming,
        max_tool_iterations=2,
        hooks=LangBotContextHooks(
            ContextCompactor(
                ContextBudget(window_tokens=40, reserve_tokens=0, keep_recent_tokens=0, summary_tokens=0),
                token_counter=counter,
            )
        ),
    )
    loop._model_only_messages = [Message(role="user", content=[ContentElement.from_image_base64(payload)])]
    events = await _collect_events(loop)
    assert counter.saw_media
    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert "Attachment content was removed by context budgeting" in events[-1].error
    assert payload not in json.dumps([message.model_dump() for message in loop.messages])


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_overflow_recovery_receives_media_and_cannot_retry_after_discarding_it(streaming):
    payload = "data:image/png;base64,cHJpdmF0ZS1vdmVyZmxvdw=="

    class OverflowModel:
        calls = 0

        async def invoke_turn(self, *, messages, **kwargs):
            self.calls += 1
            assert messages[-1].content[0].image_base64 == payload
            raise ModelCallError("context length exceeded", retryable=True)

        async def stream_turn(self, **kwargs):
            await self.invoke_turn(**kwargs)
            yield

    class DroppingRecovery(AgentLoopHooks):
        saw_media = False

        async def recover_context_overflow(self, messages, error):
            self.saw_media = messages[-1].content[0].image_base64 == payload
            return [Message(role="user", content="retry without the image")]

    model, hooks = OverflowModel(), DroppingRecovery()
    loop = AgentLoop(
        model_adapter=model,
        tool_executor=LangBotToolExecutor(AsyncMock(), set()),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Inspect this image")],
        tools=[],
        streaming=streaming,
        max_tool_iterations=2,
        hooks=hooks,
    )
    loop._model_only_messages = [Message(role="user", content=[ContentElement.from_image_base64(payload)])]
    events = await _collect_events(loop)
    assert hooks.saw_media and model.calls == 1
    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert "context length exceeded" in events[-1].error
    assert payload not in json.dumps([message.model_dump() for message in loop.messages])


@pytest.mark.asyncio
async def test_budget_cannot_keep_one_copy_of_a_twice_read_image_and_restore_the_discarded_copy():
    media = Message(role="user", content=[ContentElement.from_image_base64("data:image/png;base64,c2FtZQ==")])

    class DropDuplicate(AgentLoopHooks):
        async def prepare_model_turn(self, messages):
            assert messages[-2] == messages[-1]
            return messages[:-1]

    class NeverModel:
        async def invoke_turn(self, **kwargs):
            raise AssertionError("Only one of two media copies was budgeted")

    loop = AgentLoop(
        model_adapter=NeverModel(),
        tool_executor=LangBotToolExecutor(AsyncMock(), set()),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Inspect the two reads")],
        tools=[],
        streaming=False,
        max_tool_iterations=2,
        hooks=DropDuplicate(),
    )
    loop._model_only_messages = [media, media.model_copy(deep=True)]
    events = await _collect_events(loop)
    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert "Attachment content was removed by context budgeting" in events[-1].error


def _steering_context(*, enabled=True):
    caps = SimpleNamespace(steering_pull=enabled, steering_ack=False)
    return SimpleNamespace(context=SimpleNamespace(available_apis=caps))


@pytest.mark.asyncio
async def test_steering_puller_accepts_sdk_result_models():
    """Host steering_pull returns SDK DTOs, not plain dicts."""

    class SteeringAPI:
        ctx = _steering_context()

        async def steering_pull(self, mode="all", claim=False):
            assert not claim
            assert mode == "all"
            return SteeringPullResult.model_validate(
                {
                    "items": [
                        {
                            "claimed_run_id": "run-1",
                            "runner_id": "plugin:langbot-team/LocalAgent/default",
                            "event": {
                                "event_id": "evt-follow-up",
                                "event_type": "message.received",
                                "source": "host_adapter",
                            },
                            "input": {
                                "text": "follow-up sentinel",
                                "contents": [],
                                "attachments": [],
                            },
                        }
                    ]
                }
            )

    messages = await LangBotSteeringPuller(SteeringAPI()).pull_messages(mode="all")

    assert len(messages) == 1
    assert messages[0].role == "user"
    assert messages[0].content == "follow-up sentinel"


@pytest.mark.asyncio
async def test_steering_puller_treats_permission_denied_as_authoritative():
    """The public proxy authorization gate is authoritative for steering."""

    class SteeringAPI:
        ctx = _steering_context()

        async def steering_pull(self, mode="all", claim=False):
            assert not claim
            raise PermissionDeniedError("steering_pull is not available locally")

    messages = await LangBotSteeringPuller(SteeringAPI()).pull_messages(mode="all")

    assert messages == []


@pytest.mark.asyncio
async def test_steering_puller_skips_without_host_grant():
    api = SimpleNamespace(ctx=_steering_context(enabled=False), steering_pull=AsyncMock())
    assert await LangBotSteeringPuller(api).pull_messages(mode="all") == []
    api.steering_pull.assert_not_awaited()


def test_tool_call_request_generates_uuid_ids_for_raw_calls_without_id():
    request = ToolCallRequest.from_raw({"function": {"name": "search", "arguments": "{}"}})

    assert request.id.startswith("call_")
    assert request.id != ToolCallRequest.from_raw({"function": {"name": "search", "arguments": "{}"}}).id


@pytest.mark.parametrize("serialized", [False, True], ids=["sdk", "dict"])
def test_single_call_normalization_assigns_distinct_ids_for_empty_provider_ids(serialized):
    # Normalize one call at a time so batch deduplication cannot mask a missing ID.
    calls = [
        ToolCall(id="", type="function", function=FunctionCall(name=name, arguments="{}"))
        for name in ("search", "lookup")
    ]
    requests = [ToolCallRequest.from_raw(call.model_dump() if serialized else call) for call in calls]
    ids = [request.id for request in requests]
    assert all(ids) and len(set(ids)) == len(calls), "single tool calls need distinct nonempty IDs"
    assert [request.to_tool_call().id for request in requests] == ids
    assert all(call.id == "" for call in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", [ContentElement.from_text("Checking")]])
@pytest.mark.parametrize("ids", [("", "known", ""), ("  ", "known", "\t"), ("repeat", "known", "repeat")])
async def test_non_streaming_tool_results_keep_their_call_ids(content, ids):
    reply = Message(
        role="assistant",
        content=content,
        tool_calls=[
            ToolCall(id=call_id, type="function", function=FunctionCall(name=name, arguments="{}"))
            for call_id, name in zip(ids, ("alpha", "beta", "gamma"), strict=True)
        ],
    )
    api = SimpleNamespace(
        invoke_llm_with_usage=AsyncMock(side_effect=[reply, Message(role="assistant", content="Done")]),
        call_tool=AsyncMock(side_effect=lambda tool_name, parameters: f"{tool_name}-result"),
    )
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, {"alpha", "beta", "gamma"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Check all three")],
        tools=[],
        streaming=False,
        max_tool_iterations=2,
        hooks=LangBotContextHooks(
            ContextCompactor(ContextBudget(window_tokens=4096), token_counter=_ZeroTokenCounter())
        ),
    )

    events = await _collect_events(loop)

    assert events[-1].type == AgentLoopEventType.AGENT_END
    assert api.call_tool.await_count == 3
    follow_up = api.invoke_llm_with_usage.await_args_list[1].kwargs["messages"]
    calls = next(message.tool_calls for message in follow_up if message.tool_calls)
    assert [call.function.name for call in calls] == ["alpha", "beta", "gamma"]
    assert calls[1].id == "known"
    if ids[0].strip():
        assert calls[0].id == ids[0]
    assert all(call.id.strip() for call in calls) and len({call.id for call in calls}) == 3
    assert [call.id for call in reply.tool_calls] == list(ids)
    assert [(m.tool_call_id, m.content) for m in follow_up if m.role == "tool"] == [
        (calls[0].id, "alpha-result"),
        ("known", "beta-result"),
        (calls[2].id, "gamma-result"),
    ]


@pytest.mark.asyncio
async def test_streaming_loop_emits_turn_message_and_tool_events():
    """The core loop exposes a Pi-style lifecycle independent from RunnerResult."""

    class FakeAPI:
        def __init__(self):
            self.call_tool = AsyncMock(return_value={"value": "tool-result"})
            self.stream_calls = 0

        def invoke_llm_stream_events(self, *args, **kwargs):
            self.stream_calls += 1

            async def stream():
                if self.stream_calls == 1:
                    yield MessageChunk(
                        role="assistant",
                        content="Checking",
                        is_final=True,
                        tool_calls=[
                            ToolCall(
                                id="call-1",
                                type="function",
                                function=FunctionCall(name="allowed_tool", arguments='{"arg": "value"}'),
                            )
                        ],
                    )
                else:
                    yield MessageChunk(role="assistant", content="Done", is_final=True)

            return stream()

    api = FakeAPI()
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, {"allowed_tool"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use the tool")],
        tools=[],
        streaming=True,
        max_tool_iterations=10,
    )

    events = [event async for event in loop.run()]
    event_types = [event.type for event in events]

    assert event_types == [
        AgentLoopEventType.AGENT_START,
        AgentLoopEventType.TURN_START,
        AgentLoopEventType.MESSAGE_START,
        AgentLoopEventType.MESSAGE_UPDATE,
        AgentLoopEventType.MESSAGE_END,
        AgentLoopEventType.TOOL_EXECUTION_START,
        AgentLoopEventType.TOOL_EXECUTION_END,
        AgentLoopEventType.MESSAGE_START,
        AgentLoopEventType.MESSAGE_END,
        AgentLoopEventType.TURN_END,
        AgentLoopEventType.TURN_START,
        AgentLoopEventType.MESSAGE_START,
        AgentLoopEventType.MESSAGE_UPDATE,
        AgentLoopEventType.MESSAGE_END,
        AgentLoopEventType.TURN_END,
        AgentLoopEventType.AGENT_END,
    ]

    deltas = [
        event.chunk.content
        for event in events
        if event.type == AgentLoopEventType.MESSAGE_UPDATE and event.chunk is not None
    ]
    assert deltas == ["Checking", "CheckingDone"]
    api.call_tool.assert_awaited_once_with(tool_name="allowed_tool", parameters={"arg": "value"})


@pytest.mark.asyncio
async def test_loop_aggregates_usage_across_tool_turns():
    """The loop carries aggregate model usage to the terminal event."""

    class UsageAPI:
        def __init__(self):
            self.call_tool = AsyncMock(return_value={"value": "tool-result"})
            self.stream_calls = 0

        def invoke_llm_stream_events(self, *args, **kwargs):
            self.stream_calls += 1

            async def stream():
                if self.stream_calls == 1:
                    yield MessageChunk(
                        role="assistant",
                        content="Checking",
                        is_final=True,
                        tool_calls=[
                            ToolCall(
                                id="call-1",
                                type="function",
                                function=FunctionCall(name="allowed_tool", arguments='{"arg": "value"}'),
                            )
                        ],
                    )
                    yield {"usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}}
                else:
                    yield MessageChunk(role="assistant", content="Done", is_final=True)
                    yield {"usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}

            return stream()

    api = UsageAPI()
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, {"allowed_tool"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use the tool")],
        tools=[],
        streaming=True,
        max_tool_iterations=10,
    )

    events = [event async for event in loop.run()]
    assert events[-1].type == AgentLoopEventType.AGENT_END
    first_turn = next(event for event in events if event.type == AgentLoopEventType.TURN_END)
    assert first_turn.usage["model_calls"] == 1
    assert first_turn.usage["turns"] == [{"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}]
    assert events[-1].usage == {
        "model_calls": 2,
        "turns": [
            {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
            {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        ],
        "prompt_tokens": 12,
        "completion_tokens": 5,
        "total_tokens": 17,
    }


@pytest.mark.asyncio
async def test_streaming_model_empty_final_chunk_falls_back():
    class StreamingAPI:
        def __init__(self):
            self.model_ids: list[str] = []

        def invoke_llm_stream_events(self, *, llm_model_uuid, messages, funcs, remove_think, reasoning_level):
            self.model_ids.append(llm_model_uuid)

            async def stream():
                if llm_model_uuid == "model-1":
                    yield MessageChunk(role="assistant", content="", is_final=True)
                    return
                yield MessageChunk(role="assistant", content="fallback response", is_final=True)

            return stream()

    api = StreamingAPI()
    caller = StreamingModelCaller(
        api,
        model_ids=["model-1", "model-2"],
        messages=[Message(role="user", content="hello")],
    )

    chunks = [chunk async for chunk, _ in caller.stream()]

    assert api.model_ids == ["model-1", "model-2"]
    assert chunks[-1].content == "fallback response"
    assert caller.get_committed_model_id() == "model-2"


@pytest.mark.asyncio
async def test_streaming_model_empty_normal_stop_commits_and_preserves_usage():
    class StreamingAPI:
        def __init__(self):
            self.model_ids = []

        async def invoke_llm_stream_events(self, *, llm_model_uuid, **kwargs):
            self.model_ids.append(llm_model_uuid)
            yield {"chunk": MessageChunk(role="assistant", content=" ", is_final=False)}
            yield {
                "chunk": MessageChunk(
                    role="assistant", content="", is_final=True, provider_specific_fields={"finish_reason": "stop"}
                )
            }
            yield {"usage": {"prompt_tokens": 20, "completion_tokens": 1, "total_tokens": 21}}

    api = StreamingAPI()
    caller = StreamingModelCaller(
        api, model_ids=["model-1", "model-2"], messages=[Message(role="user", content="hello")]
    )

    chunks = [chunk async for chunk, _ in caller.stream()]

    assert api.model_ids == ["model-1"]
    assert caller.get_committed_model_id() == "model-1"
    assert chunks[-1].is_final
    assert not caller.get_tool_calls()
    assert caller.get_usage()["total_tokens"] == 21


@pytest.mark.asyncio
async def test_streaming_model_all_empty_final_chunks_fail():
    class StreamingAPI:
        def invoke_llm_stream_events(self, *, llm_model_uuid, messages, funcs, remove_think, reasoning_level):
            async def stream():
                yield MessageChunk(role="assistant", content="", is_final=True)

            return stream()

    caller = StreamingModelCaller(
        StreamingAPI(),
        model_ids=["model-1", "model-2"],
        messages=[Message(role="user", content="hello")],
    )

    with pytest.raises(ModelCallError, match="All models failed"):
        async for _chunk, _ in caller.stream():
            pass


@pytest.mark.asyncio
async def test_streaming_loop_pulls_steering_after_tool_batch():
    class RecordingModelAdapter:
        def __init__(self):
            self.turns = 0
            self.messages_by_turn: list[list[Message]] = []

        async def stream_turn(self, *, model_ids, messages, tools, visible_prefix=""):
            self.messages_by_turn.append([message.model_copy(deep=True) for message in messages])
            self.turns += 1

            if self.turns == 1:
                result = ModelTurnResult(
                    message=Message(
                        role="assistant",
                        content="Need tool",
                        tool_calls=[
                            ToolCallRequest(
                                id="call-sleep",
                                name="sleep_tool",
                                arguments="{}",
                            ).to_tool_call()
                        ],
                    ),
                    tool_calls=[
                        ToolCallRequest(
                            id="call-sleep",
                            name="sleep_tool",
                            arguments="{}",
                        )
                    ],
                    committed_model_id="model-1",
                    visible_content="Need tool",
                )
                yield ModelTurnEvent.message_delta(MessageChunk(role="assistant", content="Need tool", is_final=True))
                yield ModelTurnEvent.message_end(result)
                return

            saw_followup = any(
                message.role == "user" and message.content == "steering follow-up" for message in messages
            )
            content = "saw steering follow-up" if saw_followup else "missing steering follow-up"
            yield ModelTurnEvent.message_delta(MessageChunk(role="assistant", content=content, is_final=True))
            yield ModelTurnEvent.message_end(
                ModelTurnResult(
                    message=Message(role="assistant", content=content),
                    tool_calls=[],
                    committed_model_id="model-1",
                    visible_content=content,
                )
            )

    class ToolAPI:
        async def call_tool(self, *, tool_name, parameters):
            return {"value": "done"}

    api = ToolAPI()
    api.ctx = _steering_context()
    api.steering_pull = AsyncMock(side_effect=[{"items": [{"input": {"text": "steering follow-up"}}]}, {"items": []}])

    class NoopTokenCounter:
        async def count(self, messages: list[Message]) -> int:
            return 0

    model_adapter = RecordingModelAdapter()
    steering_puller = LangBotSteeringPuller(api)
    loop = AgentLoop(
        model_adapter=model_adapter,
        tool_executor=LangBotToolExecutor(ToolAPI(), {"sleep_tool"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use the tool")],
        tools=[],
        streaming=True,
        max_tool_iterations=10,
        hooks=LangBotContextHooks(
            ContextCompactor(ContextBudget(window_tokens=0, reserve_tokens=0), token_counter=NoopTokenCounter()),
            steering_puller=steering_puller,
        ),
    )

    events = await _collect_events(loop)

    assert api.steering_pull.await_count == 2
    assert len(model_adapter.messages_by_turn) == 2
    assert any(
        message.role == "user" and message.content == "steering follow-up"
        for message in model_adapter.messages_by_turn[1]
    )
    assert any(
        event.type == AgentLoopEventType.MESSAGE_END
        and event.message is not None
        and event.message.content == "saw steering follow-up"
        for event in events
    )


@pytest.mark.asyncio
async def test_streaming_tool_follow_up_strips_thinking_from_model_context():
    class FakeAPI:
        def __init__(self):
            self.call_tool = AsyncMock(return_value={"value": "tool-result"})
            self.stream_calls: list[list[Message]] = []

        def invoke_llm_stream_events(self, *args, **kwargs):
            self.stream_calls.append([message.model_copy(deep=True) for message in kwargs["messages"]])

            async def stream():
                if len(self.stream_calls) == 1:
                    yield MessageChunk(
                        role="assistant",
                        content="<think>private reasoning</think>\nNeed tool",
                        is_final=True,
                        tool_calls=[
                            ToolCall(
                                id="call-1",
                                type="function",
                                function=FunctionCall(name="allowed_tool", arguments='{"arg": "value"}'),
                            )
                        ],
                    )
                else:
                    yield MessageChunk(role="assistant", content="Done", is_final=True)

            return stream()

    api = FakeAPI()
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, {"allowed_tool"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use the tool")],
        tools=[],
        streaming=True,
        max_tool_iterations=10,
    )

    events = await _collect_events(loop)

    deltas = [
        event.chunk.content
        for event in events
        if event.type == AgentLoopEventType.MESSAGE_UPDATE and event.chunk is not None
    ]
    assert any("<think>private reasoning</think>" in delta for delta in deltas)
    follow_up_messages = api.stream_calls[1]
    assistant_with_tool = next(message for message in follow_up_messages if message.role == "assistant")
    assert assistant_with_tool.content == "Need tool"
    assert assistant_with_tool.tool_calls is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_loop_executes_same_batch_tools_in_parallel_and_preserves_source_order(streaming):
    class BatchModelAdapter:
        def __init__(self):
            self.turns = 0
            self.messages_by_turn: list[list[Message]] = []
            self.tool_calls = [
                ToolCallRequest(id="call-slow", name="slow_tool", arguments='{"value": "slow"}'),
                ToolCallRequest(id="call-fast", name="fast_tool", arguments='{"value": "fast"}'),
            ]

        def _next_turn(self, messages: list[Message]) -> ModelTurnResult:
            self.messages_by_turn.append(list(messages))
            self.turns += 1
            if self.turns == 1:
                return ModelTurnResult(
                    message=Message(
                        role="assistant",
                        content="Need tools",
                        tool_calls=[tool_call.to_tool_call() for tool_call in self.tool_calls],
                    ),
                    tool_calls=self.tool_calls,
                    committed_model_id="model-1",
                    visible_content="Need tools",
                )

            return ModelTurnResult(
                message=Message(role="assistant", content="Done"),
                tool_calls=[],
                committed_model_id="model-1",
                visible_content="Done",
            )

        async def invoke_turn(self, *, model_ids, messages, tools):
            return self._next_turn(messages)

        async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
            return self._next_turn(messages)

        async def stream_turn(self, *, model_ids, messages, tools, visible_prefix=""):
            result = self._next_turn(messages)
            yield ModelTurnEvent.message_delta(
                MessageChunk(role="assistant", content=result.visible_content, is_final=True)
            )
            yield ModelTurnEvent.message_end(result)

    class ConcurrentToolAPI:
        def __init__(self):
            self.active_calls = 0
            self.max_active_calls = 0
            self.both_started = asyncio.Event()

        async def call_tool(self, *, tool_name, parameters):
            self.active_calls += 1
            self.max_active_calls = max(self.max_active_calls, self.active_calls)
            if self.active_calls == 2:
                self.both_started.set()

            try:
                await self.both_started.wait()
                if tool_name == "slow_tool":
                    await asyncio.sleep(0.05)
                else:
                    await asyncio.sleep(0.001)
                return {"tool": tool_name, "value": parameters["value"]}
            finally:
                self.active_calls -= 1

    model_adapter = BatchModelAdapter()
    api = ConcurrentToolAPI()
    loop = AgentLoop(
        model_adapter=model_adapter,
        tool_executor=LangBotToolExecutor(api, {"slow_tool", "fast_tool"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use both tools")],
        tools=[],
        streaming=streaming,
        max_tool_iterations=10,
    )

    events = await asyncio.wait_for(_collect_events(loop), timeout=1)

    assert api.max_active_calls == 2

    started_tool_call_ids = [
        event.tool_call_id for event in events if event.type == AgentLoopEventType.TOOL_EXECUTION_START
    ]
    assert started_tool_call_ids == ["call-slow", "call-fast"]

    ended_tool_call_ids = [
        event.tool_call_id for event in events if event.type == AgentLoopEventType.TOOL_EXECUTION_END
    ]
    assert ended_tool_call_ids == ["call-fast", "call-slow"]

    result_message_ids = [
        event.message.tool_call_id
        for event in events
        if event.type == AgentLoopEventType.MESSAGE_END and event.message is not None and event.message.role == "tool"
    ]
    assert result_message_ids == ["call-slow", "call-fast"]

    tool_result_turns = [event for event in events if event.type == AgentLoopEventType.TURN_END and event.tool_results]
    assert len(tool_result_turns) == 1
    assert [message.tool_call_id for message in tool_result_turns[0].tool_results] == ["call-slow", "call-fast"]

    second_model_turn_tool_results = [
        message.tool_call_id for message in model_adapter.messages_by_turn[1] if message.role == "tool"
    ]
    assert second_model_turn_tool_results == ["call-slow", "call-fast"]


@pytest.mark.asyncio
async def test_loop_cancels_parallel_tool_tasks_when_generator_closes():
    class ToolBatchModelAdapter:
        async def invoke_turn(self, *, model_ids, messages, tools):
            return ModelTurnResult(
                message=Message(
                    role="assistant",
                    content="Need tools",
                    tool_calls=[
                        ToolCallRequest(id="call-a", name="tool_a", arguments="{}").to_tool_call(),
                        ToolCallRequest(id="call-b", name="tool_b", arguments="{}").to_tool_call(),
                    ],
                ),
                tool_calls=[
                    ToolCallRequest(id="call-a", name="tool_a", arguments="{}"),
                    ToolCallRequest(id="call-b", name="tool_b", arguments="{}"),
                ],
                committed_model_id="model-1",
            )

    class SleepingToolAPI:
        def __init__(self):
            self.started = asyncio.Event()
            self.cancelled: set[str] = set()
            self.active = 0

        async def call_tool(self, *, tool_name, parameters):
            self.active += 1
            if self.active == 2:
                self.started.set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                self.cancelled.add(tool_name)
                raise
            finally:
                self.active -= 1

    api = SleepingToolAPI()
    loop = AgentLoop(
        model_adapter=ToolBatchModelAdapter(),
        tool_executor=LangBotToolExecutor(api, {"tool_a", "tool_b"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use tools")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
    )

    collected: list[AgentLoopEventType] = []
    keep_open = asyncio.Event()

    async def consume_until_tools_started():
        async for event in loop.run():
            collected.append(event.type)
            if api.started.is_set():
                await keep_open.wait()

    task = asyncio.create_task(consume_until_tools_started())
    await asyncio.wait_for(api.started.wait(), timeout=1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert AgentLoopEventType.TOOL_EXECUTION_START in collected
    assert api.cancelled == {"tool_a", "tool_b"}
    assert api.active == 0


@pytest.mark.asyncio
async def test_tool_deadline_exceeded_maps_to_timeout_with_prior_usage():
    class ToolDeadlineModelAdapter:
        def __init__(self):
            self.turns = 0

        async def invoke_turn(self, *, model_ids, messages, tools):
            self.turns += 1
            return ModelTurnResult(
                message=Message(
                    role="assistant",
                    content="Need tool",
                    tool_calls=[ToolCallRequest(id="call-a", name="tool_a", arguments="{}").to_tool_call()],
                ),
                tool_calls=[ToolCallRequest(id="call-a", name="tool_a", arguments="{}")],
                committed_model_id="model-1",
                usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            )

    class DeadlineToolAPI:
        async def call_tool(self, *, tool_name, parameters):
            raise AgentAPIException(
                AgentAPIError(
                    code="deadline_exceeded",
                    message="Agent run deadline has expired",
                    retryable=True,
                )
            )

    loop = AgentLoop(
        model_adapter=ToolDeadlineModelAdapter(),
        tool_executor=LangBotToolExecutor(DeadlineToolAPI(), {"tool_a"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use tool")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
    )

    events = await _collect_events(loop)

    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == "runner.timeout"
    assert events[-1].retryable is True
    assert events[-1].usage == {
        "model_calls": 1,
        "turns": [{"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}],
        "prompt_tokens": 4,
        "completion_tokens": 2,
        "total_tokens": 6,
    }


@pytest.mark.asyncio
async def test_loop_stops_after_tool_batch_when_all_results_terminate():
    class TerminatingModelAdapter:
        def __init__(self):
            self.turns = 0

        async def invoke_turn(self, *, model_ids, messages, tools):
            self.turns += 1
            return ModelTurnResult(
                message=Message(
                    role="assistant",
                    content="Sending now",
                    tool_calls=[ToolCallRequest(id="call-1", name="send_message", arguments="{}").to_tool_call()],
                ),
                tool_calls=[ToolCallRequest(id="call-1", name="send_message", arguments="{}")],
                committed_model_id="model-1",
                visible_content="Sending now",
            )

        async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
            self.turns += 1
            raise AssertionError("terminating tool batch should skip the follow-up model turn")

    class TerminatingAPI:
        async def call_tool(self, *, tool_name, parameters):
            return {"content": "sent", "terminate": True}

    adapter = TerminatingModelAdapter()
    loop = AgentLoop(
        model_adapter=adapter,
        tool_executor=LangBotToolExecutor(TerminatingAPI(), {"send_message"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Send it")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
    )

    events = await _collect_events(loop)

    assert adapter.turns == 1
    assert events[-1].type == AgentLoopEventType.AGENT_END
    tool_messages = [
        event.message
        for event in events
        if event.type == AgentLoopEventType.MESSAGE_END and event.message is not None and event.message.role == "tool"
    ]
    assert len(tool_messages) == 1
    assert "sent" in tool_messages[0].content
    assert "terminate" not in tool_messages[0].content


@pytest.mark.asyncio
async def test_loop_continues_after_mixed_terminate_tool_batch():
    class MixedModelAdapter:
        def __init__(self):
            self.turns = 0

        async def invoke_turn(self, *, model_ids, messages, tools):
            self.turns += 1
            return ModelTurnResult(
                message=Message(
                    role="assistant",
                    content="Need tools",
                    tool_calls=[
                        ToolCallRequest(id="call-a", name="tool_a", arguments="{}").to_tool_call(),
                        ToolCallRequest(id="call-b", name="tool_b", arguments="{}").to_tool_call(),
                    ],
                ),
                tool_calls=[
                    ToolCallRequest(id="call-a", name="tool_a", arguments="{}"),
                    ToolCallRequest(id="call-b", name="tool_b", arguments="{}"),
                ],
                committed_model_id="model-1",
            )

        async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
            self.turns += 1
            return ModelTurnResult(
                message=Message(role="assistant", content="Done"),
                tool_calls=[],
                committed_model_id=committed_model_id,
                visible_content="Done",
            )

    class MixedAPI:
        async def call_tool(self, *, tool_name, parameters):
            return {"content": tool_name, "terminate": tool_name == "tool_a"}

    adapter = MixedModelAdapter()
    loop = AgentLoop(
        model_adapter=adapter,
        tool_executor=LangBotToolExecutor(MixedAPI(), {"tool_a", "tool_b"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use tools")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
    )

    events = await _collect_events(loop)

    assert adapter.turns == 2
    assert events[-1].type == AgentLoopEventType.AGENT_END
    assert any(
        event.type == AgentLoopEventType.MESSAGE_END
        and event.message is not None
        and event.message.role == "assistant"
        and event.message.content == "Done"
        for event in events
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_loop_defaults_to_parallel_without_tool_name_heuristics(streaming):
    class StatefulBatchModelAdapter:
        def __init__(self):
            self.turns = 0
            self.tool_calls = [
                ToolCallRequest(id="call-activate", name="activate", arguments='{"skill_name": "pdf"}'),
                ToolCallRequest(id="call-read", name="read_tool", arguments='{"path": "/workspace/a.txt"}'),
            ]

        def _next_turn(self, messages: list[Message]) -> ModelTurnResult:
            self.turns += 1
            if self.turns == 1:
                return ModelTurnResult(
                    message=Message(
                        role="assistant",
                        content="Need skill",
                        tool_calls=[tool_call.to_tool_call() for tool_call in self.tool_calls],
                    ),
                    tool_calls=self.tool_calls,
                    committed_model_id="model-1",
                    visible_content="Need skill",
                )

            return ModelTurnResult(
                message=Message(role="assistant", content="Done"),
                tool_calls=[],
                committed_model_id="model-1",
                visible_content="Done",
            )

        async def invoke_turn(self, *, model_ids, messages, tools):
            return self._next_turn(messages)

        async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
            return self._next_turn(messages)

        async def stream_turn(self, *, model_ids, messages, tools, visible_prefix=""):
            result = self._next_turn(messages)
            yield ModelTurnEvent.message_delta(
                MessageChunk(role="assistant", content=result.visible_content, is_final=True)
            )
            yield ModelTurnEvent.message_end(result)

    class RecordingToolAPI:
        def __init__(self):
            self.active_calls = 0
            self.max_active_calls = 0
            self.both_started = asyncio.Event()
            self.call_order: list[str] = []

        async def call_tool(self, *, tool_name, parameters):
            self.active_calls += 1
            self.max_active_calls = max(self.max_active_calls, self.active_calls)
            if self.active_calls == 2:
                self.both_started.set()
            self.call_order.append(tool_name)
            try:
                await self.both_started.wait()
                if tool_name == "activate":
                    await asyncio.sleep(0.05)
                else:
                    await asyncio.sleep(0.001)
                return {"tool": tool_name, "parameters": parameters}
            finally:
                self.active_calls -= 1

    api = RecordingToolAPI()
    loop = AgentLoop(
        model_adapter=StatefulBatchModelAdapter(),
        tool_executor=LangBotToolExecutor(api, {"activate", "read_tool"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use pdf skill")],
        tools=[],
        streaming=streaming,
        max_tool_iterations=10,
    )

    events = await asyncio.wait_for(_collect_events(loop), timeout=1)

    assert api.max_active_calls == 2
    assert api.call_order == ["activate", "read_tool"]

    started_tool_call_ids = [
        event.tool_call_id for event in events if event.type == AgentLoopEventType.TOOL_EXECUTION_START
    ]
    assert started_tool_call_ids == ["call-activate", "call-read"]

    ended_tool_call_ids = [
        event.tool_call_id for event in events if event.type == AgentLoopEventType.TOOL_EXECUTION_END
    ]
    assert ended_tool_call_ids == ["call-read", "call-activate"]

    result_message_ids = [
        event.message.tool_call_id
        for event in events
        if event.type == AgentLoopEventType.MESSAGE_END and event.message is not None and event.message.role == "tool"
    ]
    assert result_message_ids == ["call-activate", "call-read"]


@pytest.mark.asyncio
async def test_loop_serial_mode_forces_serial_execution_for_ordinary_tools():
    class OrdinaryBatchModelAdapter:
        def __init__(self):
            self.turns = 0
            self.tool_calls = [
                ToolCallRequest(id="call-a", name="tool_a", arguments="{}"),
                ToolCallRequest(id="call-b", name="tool_b", arguments="{}"),
            ]

        async def invoke_turn(self, *, model_ids, messages, tools):
            self.turns += 1
            if self.turns == 1:
                return ModelTurnResult(
                    message=Message(
                        role="assistant",
                        content="Need tools",
                        tool_calls=[tool_call.to_tool_call() for tool_call in self.tool_calls],
                    ),
                    tool_calls=self.tool_calls,
                    committed_model_id="model-1",
                    visible_content="Need tools",
                )
            return ModelTurnResult(
                message=Message(role="assistant", content="Done"),
                tool_calls=[],
                committed_model_id="model-1",
            )

        async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
            return await self.invoke_turn(model_ids=[committed_model_id], messages=messages, tools=tools)

    class RecordingToolAPI:
        def __init__(self):
            self.active_calls = 0
            self.max_active_calls = 0

        async def call_tool(self, *, tool_name, parameters):
            self.active_calls += 1
            self.max_active_calls = max(self.max_active_calls, self.active_calls)
            try:
                await asyncio.sleep(0.001)
                return {"tool": tool_name}
            finally:
                self.active_calls -= 1

    api = RecordingToolAPI()
    loop = AgentLoop(
        model_adapter=OrdinaryBatchModelAdapter(),
        tool_executor=LangBotToolExecutor(api, {"tool_a", "tool_b"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use tools")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
        tool_execution_mode=ToolExecutionMode.SERIAL,
    )

    await _collect_events(loop)

    assert api.max_active_calls == 1


@pytest.mark.asyncio
async def test_loop_runs_pi_style_hooks_around_turns_and_tools():
    class HookedModelAdapter:
        def __init__(self):
            self.turns = 0

        async def invoke_turn(self, *, model_ids, messages, tools):
            self.turns += 1
            return ModelTurnResult(
                message=Message(
                    role="assistant",
                    content="Need tool",
                    tool_calls=[
                        ToolCallRequest(id="call-1", name="allowed_tool", arguments='{"arg": "value"}').to_tool_call()
                    ],
                ),
                tool_calls=[ToolCallRequest(id="call-1", name="allowed_tool", arguments='{"arg": "value"}')],
                committed_model_id="model-1",
                visible_content="Need tool",
            )

        async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
            self.turns += 1
            return ModelTurnResult(
                message=Message(role="assistant", content="Done"),
                tool_calls=[],
                committed_model_id=committed_model_id,
                visible_content="Done",
            )

    class HookAPI:
        async def call_tool(self, *, tool_name, parameters):
            return {"ok": True, "arg": parameters["arg"]}

    class TrackingHooks(AgentLoopHooks):
        def __init__(self):
            self.prepare_model_turn_calls = 0
            self.before_tool_ids: list[str] = []
            self.after_tool_ids: list[str] = []
            self.prepare_next_turn_tool_ids: list[str] = []
            self.stop_checks = 0

        async def prepare_model_turn(self, messages: list[Message]) -> list[Message]:
            self.prepare_model_turn_calls += 1
            return [message.model_copy(deep=True) for message in messages]

        async def before_tool_call(self, prepared):
            self.before_tool_ids.append(prepared.request.id)
            return prepared

        async def after_tool_call(self, outcome):
            self.after_tool_ids.append(outcome.request.id)
            return outcome

        async def should_stop_after_turn(self, result, messages):
            self.stop_checks += 1
            return False

        async def prepare_next_turn(self, messages, result, tool_results):
            self.prepare_next_turn_tool_ids = [message.tool_call_id for message in tool_results]
            return [message.model_copy(deep=True) for message in messages]

    hooks = TrackingHooks()
    loop = AgentLoop(
        model_adapter=HookedModelAdapter(),
        tool_executor=LangBotToolExecutor(HookAPI(), {"allowed_tool"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use tool")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
        hooks=hooks,
    )

    events = await _collect_events(loop)

    assert AgentLoopEventType.RUN_FAILED not in [event.type for event in events]
    assert hooks.prepare_model_turn_calls == 2
    assert hooks.before_tool_ids == ["call-1"]
    assert hooks.after_tool_ids == ["call-1"]
    assert hooks.prepare_next_turn_tool_ids == ["call-1"]
    assert hooks.stop_checks == 2


@pytest.mark.asyncio
async def test_loop_converts_before_tool_hook_exception_to_run_failed():
    class ToolRequestModelAdapter:
        async def invoke_turn(self, *, model_ids, messages, tools):
            return ModelTurnResult(
                message=Message(
                    role="assistant",
                    content="",
                    tool_calls=[ToolCallRequest(id="call-1", name="allowed_tool", arguments="{}").to_tool_call()],
                ),
                tool_calls=[ToolCallRequest(id="call-1", name="allowed_tool", arguments="{}")],
                committed_model_id="model-1",
            )

        async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
            raise AssertionError("tool hook failure should stop before next model turn")

    class HookAPI:
        async def call_tool(self, *, tool_name, parameters):
            return {"ok": True}

    class FailingHooks(AgentLoopHooks):
        async def before_tool_call(self, prepared):
            raise RuntimeError("before hook failed")

    loop = AgentLoop(
        model_adapter=ToolRequestModelAdapter(),
        tool_executor=LangBotToolExecutor(HookAPI(), {"allowed_tool"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use tool")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
        hooks=FailingHooks(),
    )

    events = await _collect_events(loop)

    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == "runner.tool_error"
    assert "before hook failed" in events[-1].error


@pytest.mark.asyncio
async def test_loop_converts_prepare_next_turn_hook_exception_to_run_failed():
    class ToolRequestModelAdapter:
        async def invoke_turn(self, *, model_ids, messages, tools):
            return ModelTurnResult(
                message=Message(
                    role="assistant",
                    content="",
                    tool_calls=[ToolCallRequest(id="call-1", name="allowed_tool", arguments="{}").to_tool_call()],
                ),
                tool_calls=[ToolCallRequest(id="call-1", name="allowed_tool", arguments="{}")],
                committed_model_id="model-1",
            )

        async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
            raise AssertionError("prepare_next_turn failure should stop before next model turn")

    class HookAPI:
        async def call_tool(self, *, tool_name, parameters):
            return {"ok": True}

    class FailingHooks(AgentLoopHooks):
        async def prepare_next_turn(self, messages, result, tool_results):
            raise RuntimeError("next turn preparation failed")

    loop = AgentLoop(
        model_adapter=ToolRequestModelAdapter(),
        tool_executor=LangBotToolExecutor(HookAPI(), {"allowed_tool"}),
        model_ids=["model-1"],
        messages=[Message(role="user", content="Use tool")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
        hooks=FailingHooks(),
    )

    events = await _collect_events(loop)

    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == "runner.tool_error"
    assert "next turn preparation failed" in events[-1].error


@pytest.mark.asyncio
@pytest.mark.parametrize("method_name", ["should_stop_after_turn", "after_model_turn"])
async def test_loop_converts_after_model_hook_exception_to_run_failed(method_name):
    class DoneModelAdapter:
        async def invoke_turn(self, *, model_ids, messages, tools):
            return ModelTurnResult(
                message=Message(role="assistant", content="Done"),
                tool_calls=[],
                committed_model_id="model-1",
                visible_content="Done",
            )

    class FailingHooks(AgentLoopHooks):
        async def should_stop_after_turn(self, result, messages):
            if method_name == "should_stop_after_turn":
                raise RuntimeError("stop hook failed")
            return False

        async def after_model_turn(self, result, messages):
            if method_name == "after_model_turn":
                raise RuntimeError("after model hook failed")
            return [message.model_copy(deep=True) for message in messages]

    loop = AgentLoop(
        model_adapter=DoneModelAdapter(),
        tool_executor=LangBotToolExecutor(AsyncMock(), set()),
        model_ids=["model-1"],
        messages=[Message(role="user", content="hello")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
        hooks=FailingHooks(),
    )

    events = await _collect_events(loop)

    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == "runner.error"
    assert "hook failed" in events[-1].error


@pytest.mark.asyncio
async def test_non_streaming_loop_recovers_context_overflow_before_visible_failure():
    class OverflowModelAdapter:
        def __init__(self):
            self.calls: list[list[Message]] = []

        async def invoke_turn(self, *, model_ids, messages, tools):
            self.calls.append([message.model_copy(deep=True) for message in messages])
            if len(self.calls) == 1:
                raise ModelCallError("context length exceeded", retryable=True)
            return ModelTurnResult(
                message=Message(role="assistant", content="Recovered"),
                tool_calls=[],
                committed_model_id="model-1",
                visible_content="Recovered",
            )

        async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
            raise AssertionError("committed turn should not be used")

    class RecoveryHooks(AgentLoopHooks):
        def __init__(self):
            self.recover_calls = 0

        async def recover_context_overflow(self, messages: list[Message], error: Exception) -> list[Message] | None:
            self.recover_calls += 1
            return [Message(role="user", content="short retry context")]

    model_adapter = OverflowModelAdapter()
    hooks = RecoveryHooks()
    loop = AgentLoop(
        model_adapter=model_adapter,
        tool_executor=LangBotToolExecutor(AsyncMock(), set()),
        model_ids=["model-1"],
        messages=[Message(role="user", content="long context")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
        hooks=hooks,
    )

    events = await _collect_events(loop)

    assert hooks.recover_calls == 1
    assert len(model_adapter.calls) == 2
    assert model_adapter.calls[1][0].content == "short retry context"
    assert [event.type for event in events].count(AgentLoopEventType.TURN_START) == 1
    assert AgentLoopEventType.RUN_FAILED not in [event.type for event in events]


def _empty_stop_stream_api(contents_by_model: dict[str, str]):
    """Streaming API double: each model answers with one final stop chunk."""

    class EmptyStopAPI:
        def __init__(self):
            self.model_ids: list[str] = []

        async def invoke_llm_stream_events(self, *, llm_model_uuid, **kwargs):
            self.model_ids.append(llm_model_uuid)
            yield {
                "chunk": MessageChunk(
                    role="assistant",
                    content=contents_by_model[llm_model_uuid],
                    is_final=True,
                    provider_specific_fields={"finish_reason": "stop"},
                )
            }
            yield {"usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}

    return EmptyStopAPI()


@pytest.mark.asyncio
async def test_streaming_empty_first_answer_fails_run_instead_of_completing():
    """LANG-427: an empty answer (no text, no tool calls) must not be reported as success."""
    api = _empty_stop_stream_api({"model-1": ""})
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, set()),
        model_ids=["model-1"],
        messages=[Message(role="user", content="你好")],
        tools=[],
        streaming=True,
        max_tool_iterations=10,
    )

    events = await _collect_events(loop)

    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == "runner.empty_response"
    assert events[-1].retryable is True
    assert "model-1" in events[-1].error
    assert not any(event.type == AgentLoopEventType.AGENT_END for event in events)


@pytest.mark.asyncio
async def test_streaming_empty_first_answer_falls_back_to_next_model():
    api = _empty_stop_stream_api({"model-1": "  ", "model-2": "Hello from fallback"})
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, set()),
        model_ids=["model-1", "model-2"],
        messages=[Message(role="user", content="你好")],
        tools=[],
        streaming=True,
        max_tool_iterations=10,
    )

    events = await _collect_events(loop)

    assert api.model_ids == ["model-1", "model-2"]
    assert events[-1].type == AgentLoopEventType.AGENT_END
    final = [e.message for e in events if e.type == AgentLoopEventType.MESSAGE_END and e.message is not None]
    assert final[-1].content == "Hello from fallback"
    assert all(m.content.strip() for m in loop.messages if m.role == "assistant")
    assert [e.chunk.content for e in events if e.type == AgentLoopEventType.MESSAGE_UPDATE] == ["Hello from fallback"]


@pytest.mark.asyncio
async def test_non_streaming_empty_first_answer_falls_back_then_fails():
    class EmptyModelAdapter:
        def __init__(self):
            self.calls: list[list[str]] = []

        async def invoke_turn(self, *, model_ids, messages, tools):
            self.calls.append(list(model_ids))
            return ModelTurnResult(
                message=Message(role="assistant", content=""),
                tool_calls=[],
                committed_model_id=model_ids[0],
                usage={"prompt_tokens": 3, "completion_tokens": 0, "total_tokens": 3},
            )

        async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
            raise AssertionError("no model should be committed after an empty answer")

    adapter = EmptyModelAdapter()
    loop = AgentLoop(
        model_adapter=adapter,
        tool_executor=LangBotToolExecutor(AsyncMock(), set()),
        model_ids=["model-1", "model-2"],
        messages=[Message(role="user", content="你好")],
        tools=[],
        streaming=False,
        max_tool_iterations=10,
    )

    events = await _collect_events(loop)

    assert adapter.calls == [["model-1"], ["model-2"]]
    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == "runner.empty_response"
    assert events[-1].usage["model_calls"] == 2


class _ZeroTokenCounter:
    async def count(self, messages: list[Message]) -> int:
        return 0


def _content_policy_loop(model_adapter, history: list[Message], current: list[Message]) -> AgentLoop:
    from pkg.context_pipeline import ContextFrame

    frame = ContextFrame(
        prompt=[Message(role="system", content="You are a helpful assistant.")],
        history=history,
        current=current,
    )
    return AgentLoop(
        model_adapter=model_adapter,
        tool_executor=LangBotToolExecutor(AsyncMock(), set()),
        model_ids=["model-1"],
        messages=frame.to_messages(),
        tools=[],
        streaming=False,
        max_tool_iterations=10,
        hooks=LangBotContextHooks(
            ContextCompactor(ContextBudget(window_tokens=0, reserve_tokens=0), token_counter=_ZeroTokenCounter()),
            initial_frame=frame,
        ),
    )


class _AuditingModelAdapter:
    """Refuses every request whose messages contain the flagged text."""

    def __init__(self, flagged: str):
        self.flagged = flagged
        self.calls: list[list[Message]] = []

    async def invoke_turn(self, *, model_ids, messages, tools):
        self.calls.append([message.model_copy(deep=True) for message in messages])
        if any(message.content == self.flagged for message in messages):
            raise ModelCallError("Model request failed: blocked", retryable=False, code="content_policy")
        return ModelTurnResult(
            message=Message(role="assistant", content="Answer"),
            tool_calls=[],
            committed_model_id="model-1",
            visible_content="Answer",
        )

    async def invoke_committed_turn(self, *, committed_model_id, messages, tools):
        raise AssertionError("committed turn should not be used")


@pytest.mark.asyncio
async def test_content_policy_refusal_retries_without_unanswered_history_messages():
    adapter = _AuditingModelAdapter("flagged earlier input")
    loop = _content_policy_loop(
        adapter,
        history=[
            Message(role="user", content="hello"),
            Message(role="assistant", content="hi"),
            Message(role="user", content="flagged earlier input"),
            Message(role="user", content="another unanswered input"),
        ],
        current=[Message(role="user", content="why is it unavailable")],
    )

    events = await _collect_events(loop)

    assert AgentLoopEventType.RUN_FAILED not in [event.type for event in events]
    assert len(adapter.calls) == 2
    assert [message.content for message in adapter.calls[1]] == [
        "You are a helpful assistant.",
        "hello",
        "hi",
        "why is it unavailable",
    ]


@pytest.mark.asyncio
async def test_content_policy_refusal_of_current_input_fails_after_bounded_retries():
    adapter = _AuditingModelAdapter("flagged current input")
    loop = _content_policy_loop(
        adapter,
        history=[Message(role="assistant", content="hi"), Message(role="user", content="unanswered")],
        current=[Message(role="user", content="flagged current input")],
    )

    events = await _collect_events(loop)

    # Full history, then without the unanswered message, then prompt plus current input only.
    assert [len(call) for call in adapter.calls] == [4, 3, 2]
    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == "runner.content_policy"


@pytest.mark.asyncio
async def test_content_policy_refusal_anywhere_in_history_retries_with_current_input_only():
    adapter = _AuditingModelAdapter("flagged answered input")
    loop = _content_policy_loop(
        adapter,
        history=[
            Message(role="user", content="flagged answered input"),
            Message(role="assistant", content="hi"),
        ],
        current=[Message(role="user", content="next question")],
    )

    events = await _collect_events(loop)

    assert AgentLoopEventType.RUN_FAILED not in [event.type for event in events]
    assert [message.content for message in adapter.calls[-1]] == ["You are a helpful assistant.", "next question"]
    assert len(adapter.calls) == 2


@pytest.mark.asyncio
async def test_content_policy_refusal_without_history_does_not_retry():
    adapter = _AuditingModelAdapter("flagged current input")
    loop = _content_policy_loop(adapter, history=[], current=[Message(role="user", content="flagged current input")])

    events = await _collect_events(loop)

    assert len(adapter.calls) == 1
    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == "runner.content_policy"


@pytest.mark.asyncio
async def test_other_model_errors_keep_unanswered_history():
    class FailingAdapter(_AuditingModelAdapter):
        async def invoke_turn(self, *, model_ids, messages, tools):
            self.calls.append(list(messages))
            raise ModelCallError("Model request failed: bad request", retryable=False)

    adapter = FailingAdapter("unused")
    loop = _content_policy_loop(
        adapter,
        history=[Message(role="assistant", content="hi"), Message(role="user", content="unanswered")],
        current=[Message(role="user", content="now")],
    )

    events = await _collect_events(loop)

    assert len(adapter.calls) == 1
    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == "runner.llm_error"


@pytest.mark.parametrize("stage", ["invoke", "stream", "committed", "hidden", "empty", "twice"])
async def test_native_pdf_retries_only_once_before_commit(stage):
    reader = "langbot_read_input_attachment"
    payload = "data:application/pdf;base64,JVBERg=="
    refusal = AgentAPIException(AgentAPIError(code="unsupported_pdf_input", message="unsupported"))
    if stage == "hidden":
        refusal.error.details["stream_started"] = True
    requests = []

    async def read(*, ref, mode):
        assert ref == "att-1"
        if mode == "native":
            return [{"type": "file_base64", "file_base64": payload}]
        assert mode == "text"
        return [
            {
                "type": "text",
                "text": json.dumps(
                    {
                        "artifact": {"ref": ref},
                        "mode": mode,
                        "text": "[Page 1]\n" if stage == "empty" else "pdf-marker",
                        "notice": "No layout or images",
                    }
                ),
            }
        ]

    def respond(messages, llm_model_uuid, **kwargs):
        assert llm_model_uuid == "primary"
        requests.append(messages)
        if len(requests) == 1:
            return Message(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(
                        id="read-1",
                        type="function",
                        function=FunctionCall(name=reader, arguments=json.dumps({"ref": "att-1", "mode": "native"})),
                    )
                ],
            )
        if len(requests) == 2:
            assert payload in str(messages)
            raise refusal
        assert payload not in str(messages) and "pdf-marker" in str(messages)
        if stage == "twice":
            raise refusal
        return Message(role="assistant", content="Done")

    async def stream(**kwargs):
        if stage == "committed" and len(requests) == 1:
            # A tool call commits the stream even though there is no visible text.
            yield MessageChunk(
                role="assistant",
                content="",
                is_final=False,
                tool_calls=[
                    ToolCall(id="partial", type="function", function=FunctionCall(name=reader, arguments="{}"))
                ],
            )
        result = respond(**kwargs)
        yield MessageChunk(role="assistant", content=result.content, tool_calls=result.tool_calls, is_final=True)

    api = SimpleNamespace(invoke_llm_with_usage=AsyncMock(side_effect=respond), invoke_llm_stream_events=stream)
    executor = LangBotToolExecutor(api, {reader})
    executor.local_tools[reader] = AsyncMock(side_effect=read)
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=executor,
        model_ids=["primary", "backup"],
        messages=[Message(role="user", content="Inspect PDF")],
        tools=[],
        streaming=stage in ("stream", "committed", "hidden"),
        max_tool_iterations=2,
    )
    events = [event async for event in loop.run()]
    assert len(requests) == (2 if stage in ("committed", "hidden", "empty") else 3)
    assert executor.local_tools[reader].await_count == (1 if stage in ("committed", "hidden") else 2)
    assert (events[-1].type == AgentLoopEventType.AGENT_END) == (stage in ("invoke", "stream"))
    assert all(payload not in str(event.message) for event in events)


@pytest.mark.parametrize("suffix", [False, True])
async def test_pdf_refusal_is_not_replaced_with_token_estimation(suffix):
    from pkg.context_pipeline import HostContextTokenCounter

    refusal = AgentAPIException(AgentAPIError(code="unsupported_pdf_input", message="unsupported"))
    api = SimpleNamespace(
        count_tokens=AsyncMock(side_effect=refusal), count_tokens_with_suffix=AsyncMock(side_effect=refusal)
    )
    counter = HostContextTokenCounter(api, "primary")
    messages = [Message(role="user", content="a"), Message(role="user", content="b")]
    with pytest.raises(ModelCallError) as error:
        if suffix:
            await counter.count_suffix(messages, 1, 1000)
        else:
            await counter.count(messages)
    assert error.value.code == "unsupported_pdf_input"
    assert not counter.using_estimate


@pytest.mark.parametrize("stage", ["invoke", "stream", "hidden", "visible"])
async def test_tool_refusal_only_tries_uncommitted_candidates_and_preserves_final_error(stage):
    attempted = []

    def refuse(llm_model_uuid, **kwargs):
        attempted.append(llm_model_uuid)
        error = AgentAPIError(code="unsupported_tools", message="Tools rejected")
        if stage == "hidden":
            error.details["stream_started"] = True
        raise AgentAPIException(error)

    async def stream(**kwargs):
        if stage == "visible":
            yield MessageChunk(role="assistant", content="partial", is_final=False)
        refuse(**kwargs)

    api = SimpleNamespace(invoke_llm_with_usage=AsyncMock(side_effect=refuse), invoke_llm_stream_events=stream)
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, set()),
        model_ids=["primary", "backup"],
        messages=[Message(role="user", content="Look up a record")],
        tools=[],
        streaming=stage != "invoke",
        max_tool_iterations=2,
    )
    events = await _collect_events(loop)
    assert attempted == (["primary", "backup"] if stage in ("invoke", "stream") else ["primary"])
    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == "runner.unsupported_tools"
    assert events[-1].retryable is False
