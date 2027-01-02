import asyncio
import time
from types import SimpleNamespace

import pytest
from langbot_plugin.api.entities.builtin.provider.message import ContentElement, FunctionCall, MessageChunk, ToolCall
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources, ModelResource
from langbot_plugin.api.proxies.runner import RunnerAPIProxy
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction
from langbot_plugin.entities.io.errors import ActionCallError, ActionCallTimeoutError

from pkg.agent_core import AgentLoop, AgentLoopEventType, LangBotModelAdapter, LangBotToolExecutor
from pkg.model_calling import StreamingModelCaller
from tests.test_runner import make_context


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("timeout", "runner.timeout"),
        ("content_policy", "runner.content_policy"),
        ("unsupported_pdf_input", "runner.unsupported_pdf_input"),
        ("unsupported_tools", "runner.unsupported_tools"),
        ("context_length", "runner.llm_error"),
        ("codex_upstream_failure", "runner.llm_error"),
    ],
)
@pytest.mark.parametrize("models", [["primary"], ["primary", "fallback"]])
async def test_hidden_provider_output_prevents_replay_and_context_recovery(code, expected, models):
    ctx = make_context(resources=AgentResources(models=[ModelResource(model_id=m) for m in models]))
    calls = []

    class Transport:
        async def call_action(self, action, data, *args, **kwargs):
            assert action == PluginToRuntimeAction.GET_LANGBOT_VERSION
            return {"api_features": ["llm.reasoning_level"]}

        async def call_action_generator(self, action, data, timeout):
            assert action == PluginToRuntimeAction.INVOKE_LLM_STREAM
            calls.append(data["llm_model_uuid"])
            error = {"code": code, "message": "provider refused", "details": {"stream_started": True}}
            raise ActionCallError("refused", {"error": error})
            yield  # pragma: no cover

    api = RunnerAPIProxy(ctx=ctx, plugin_runtime_handler=Transport())
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, set()),
        model_ids=models,
        messages=[],
        tools=[],
        streaming=True,
        max_tool_iterations=1,
    )

    async def unexpected_recovery(*args):
        pytest.fail("A committed model turn cannot be replayed")

    loop.hooks.recover_content_policy = unexpected_recovery
    loop.hooks.recover_context_overflow = unexpected_recovery
    events = [event async for event in loop.run()]
    assert calls == ["primary"]
    assert events[-1].type == AgentLoopEventType.RUN_FAILED
    assert events[-1].code == expected
    assert events[-1].error == "provider refused"
    assert not events[-1].retryable


@pytest.mark.parametrize(
    ("case", "streaming"),
    [(case, mode) for case in ("idle", "expired", "host", "no_fallback") for mode in (True, False)]
    + [("partial", True)],
)
async def test_only_an_idle_model_rpc_before_output_can_fall_back(case, streaming):
    models = ["primary"] if case == "no_fallback" else ["primary", "fallback"]
    ctx = make_context(resources=AgentResources(models=[ModelResource(model_id=m) for m in models]))
    ctx.runtime.deadline_at = time.time() + 300
    calls = []

    class Transport:
        async def call_action(self, action, data, *args, **kwargs):
            if action == PluginToRuntimeAction.GET_LANGBOT_VERSION:
                return {"api_features": ["llm.reasoning_level"]}
            assert action == PluginToRuntimeAction.INVOKE_LLM
            calls.append(data["llm_model_uuid"])
            if calls[-1] == "fallback":
                return {"message": {"role": "assistant", "content": "ok"}}
            self.fail_primary()

        def fail_primary(self):
            if case == "host":
                raise ActionCallError("expired", {"code": "deadline_exceeded", "message": "expired"})
            if case == "expired":
                ctx.runtime.deadline_at = time.time() - 1
            raise ActionCallTimeoutError("idle model request")

        async def call_action_generator(self, action, data, timeout):
            assert action == PluginToRuntimeAction.INVOKE_LLM_STREAM
            calls.append(data["llm_model_uuid"])
            if calls[-1] == "fallback":
                yield {"chunk": {"role": "assistant", "content": "ok", "is_final": True}}
                return
            if case == "partial":
                yield {"chunk": {"role": "assistant", "content": "partial", "is_final": False}}
            self.fail_primary()

    api = RunnerAPIProxy(ctx=ctx, plugin_runtime_handler=Transport())
    loop = AgentLoop(
        model_adapter=LangBotModelAdapter(api),
        tool_executor=LangBotToolExecutor(api, set()),
        model_ids=models,
        messages=[],
        tools=[],
        streaming=streaming,
        max_tool_iterations=1,
    )
    events = [event async for event in loop.run()]
    if case == "idle":
        assert calls == ["primary", "fallback"]
        assert events[-1].type == AgentLoopEventType.AGENT_END
        assert events[-1].messages[-1].content == "ok"
    else:
        assert calls == ["primary"]
        assert events[-1].type == AgentLoopEventType.RUN_FAILED
        assert events[-1].code == "runner.timeout"


@pytest.mark.asyncio
async def test_fast_stream_coalesces_without_losing_text_reasoning_or_arguments(monkeypatch):
    monkeypatch.setattr("pkg.model_calling.time", SimpleNamespace(monotonic=lambda: 1.0))

    async def provider(**kwargs):
        for i in range(1000):
            yield MessageChunk(
                role="assistant",
                content="字",
                provider_specific_fields={"reasoning_content": "想"},
                tool_calls=[ToolCall(id="call", type="function", function=FunctionCall(name="tool", arguments="a"))],
                is_final=i == 999,
            )

    caller = StreamingModelCaller(SimpleNamespace(invoke_llm_stream_events=provider), ["model"], [])
    values = [chunk async for chunk, _ in caller.stream()]
    assert len(values) == 2
    assert [chunk.msg_sequence for chunk in values] == [1, 2]
    assert [chunk.is_final for chunk in values] == [False, True]
    assert values[-1].content == "字" * 1000
    fields = values[-1].provider_specific_fields
    assert fields and fields.get("reasoning_content") == "想" * 1000, "streamed snapshot lost accumulated reasoning"
    assert values[-1].tool_calls[0].function.arguments == "a" * 1000


@pytest.mark.asyncio
async def test_stream_flushes_at_interval_and_final_then_reads_usage(monkeypatch):
    times = iter([0.0, 0.049, 0.050, 0.051])
    monkeypatch.setattr("pkg.model_calling.time", SimpleNamespace(monotonic=lambda: next(times)))

    async def provider(**kwargs):
        for text in "abcd":
            yield MessageChunk(role="assistant", content=text, is_final=text == "d")
        yield {"usage": {"total_tokens": 42}}

    caller = StreamingModelCaller(SimpleNamespace(invoke_llm_stream_events=provider), ["model"], [])
    snapshots = [(chunk.content, chunk.msg_sequence, delta) async for chunk, delta in caller.stream()]
    assert snapshots == [("a", 1, True), ("abc", 2, True), ("abcd", 3, False)]
    assert caller.get_usage() == {"total_tokens": 42}


@pytest.mark.asyncio
async def test_close_after_first_snapshot_closes_underlying_provider():
    closed = asyncio.Event()

    async def provider(**kwargs):
        try:
            yield MessageChunk(role="assistant", content="first")
            await asyncio.Event().wait()
        finally:
            closed.set()

    caller = StreamingModelCaller(SimpleNamespace(invoke_llm_stream_events=provider), ["model"], [])
    stream = caller.stream()
    await anext(stream)
    await stream.aclose()
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("primary", ["success", "raises", "ends"])
@pytest.mark.parametrize("blocks", [False, True])
async def test_stream_preserves_winning_leading_whitespace_without_committing_early(primary, blocks):
    calls = []

    def chunk(text):
        content = [ContentElement.from_text(char) for char in text] if blocks else text
        return MessageChunk(role="assistant", content=content)

    async def provider(**kwargs):
        model = kwargs["llm_model_uuid"]
        calls.append(model)
        if model == "primary" and primary != "success":
            yield chunk("\t")
            if primary == "raises":
                raise RuntimeError("candidate unavailable")
            yield MessageChunk(role="assistant", content="", is_final=True)
            return

        yield chunk("\n")
        yield MessageChunk(role="assistant", content="")  # transport frame
        yield chunk("    ")
        yield chunk("def run():")
        yield MessageChunk(role="assistant", content="\n        pass", is_final=True)
        yield {"usage": {"total_tokens": 17}}

    caller = StreamingModelCaller(SimpleNamespace(invoke_llm_stream_events=provider), ["primary", "fallback"], [])
    snapshots = [chunk async for chunk, _ in caller.stream()]
    assert calls == (["primary"] if primary == "success" else ["primary", "fallback"])
    assert caller.get_committed_model_id() == calls[-1]
    assert snapshots[0].content == "\n    def run():"
    assert snapshots[-1].content == "\n    def run():\n        pass"
    assert caller.get_accumulated_content() == snapshots[-1].content
    assert snapshots[-1].is_final
    assert caller.get_usage() == {"total_tokens": 17}


@pytest.mark.asyncio
async def test_fallback_does_not_inherit_failed_candidate_usage():
    async def provider(**kwargs):
        if kwargs["llm_model_uuid"] == "primary":
            yield {"usage": {"total_tokens": 19}}
            raise RuntimeError("no visible response")
        yield MessageChunk(role="assistant", content="ok", is_final=True)

    caller = StreamingModelCaller(SimpleNamespace(invoke_llm_stream_events=provider), ["primary", "fallback"], [])
    assert [chunk.content async for chunk, _ in caller.stream()] == ["ok"]
    assert caller.get_committed_model_id() == "fallback"
    assert caller.get_usage() is None, "usage leaked across candidates"


@pytest.mark.asyncio
async def test_usage_on_the_first_and_only_visible_frame_is_preserved():
    async def provider(**kwargs):
        yield {"chunk": {"role": "assistant", "content": "done", "is_final": True}, "usage": {"total_tokens": 5}}

    caller = StreamingModelCaller(SimpleNamespace(invoke_llm_stream_events=provider), ["model"], [])
    assert [chunk.content async for chunk, _ in caller.stream()] == ["done"]
    assert caller.get_usage() == {"total_tokens": 5}
