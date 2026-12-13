"""Run-local token counts retain provider semantics without duplicate Host RPCs."""

from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message
from langbot_plugin.api.entities.builtin.runner.resources import ModelResource

from pkg.context_pipeline import (
    ContextBudget,
    ContextCompactor,
    ContextTokenCounter,
    ContextUsageAnchor,
    HostContextTokenCounter,
)
from pkg.run_assembly import AgentRunAssembler
from tests.test_runner import FakeRunnerAPIProxy, make_context


@pytest.mark.asyncio
async def test_empty_input_keeps_provider_count_and_reuse_is_run_local():
    api = FakeRunnerAPIProxy()
    api.count_tokens = AsyncMock(return_value=7)
    counter = HostContextTokenCounter(api, "model-1")

    assert await counter.count([]) == 7
    assert await counter.count([]) == 7
    api.count_tokens.assert_awaited_once_with(
        llm_model_uuid="model-1", messages=[], funcs=[], reasoning_level="provider_default"
    )

    assert await HostContextTokenCounter(api, "model-1").count([]) == 7
    assert api.count_tokens.await_count == 2


@pytest.mark.asyncio
async def test_count_reuse_tracks_message_content_model_and_reasoning():
    api = FakeRunnerAPIProxy()
    api.count_tokens = AsyncMock(side_effect=[11, 12, 13, 14, 15])
    counter = HostContextTokenCounter(api, "model-1")
    message = Message(role="user", content="original")

    assert await counter.count([message]) == 11
    assert await counter.count([message.model_copy(deep=True)]) == 11
    message.content = "changed"
    assert await counter.count([message]) == 12
    message.provider_specific_fields = {"signature": "changed"}
    assert await counter.count([message]) == 13
    counter.model_id = "model-2"
    assert await counter.count([message]) == 14
    counter.reasoning_level = "high"
    assert await counter.count([message]) == 15


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [True, -1, "7", RuntimeError("Host unavailable")])
async def test_failed_or_invalid_counts_switch_to_run_local_estimates(failure):
    api = FakeRunnerAPIProxy()
    api.count_tokens = AsyncMock(side_effect=[failure, 9])
    counter = HostContextTokenCounter(api, "model-1")

    tokens = await counter.count([])
    assert tokens > 0
    assert await counter.count([]) == tokens
    assert api.count_tokens.await_count == 1


@pytest.mark.asyncio
async def test_initial_assembly_and_model_hook_share_counts():
    api = FakeRunnerAPIProxy(models=[ModelResource(model_id="model-1")])
    context = make_context(
        config={
            "model": {"primary": "model-1"},
            "prompt": [{"role": "system", "content": "Keep the sentinel"}],
            "date-grounding": False,
        },
        input_text="request sentinel",
    )
    assembly = await AgentRunAssembler(api, context).assemble()
    prepared = await assembly.hooks.prepare_model_turn([])

    assert [(message.role, message.content) for message in prepared] == [
        ("system", "Keep the sentinel"),
        ("user", "request sentinel"),
    ]
    api.count_tokens.assert_awaited_once()
    assert api.count_tokens.await_args.kwargs["messages"] == prepared


@pytest.mark.asyncio
async def test_runtime_frame_counts_clean_input_once_and_keeps_independent_snapshots():
    counter = AsyncMock(spec=ContextTokenCounter)
    counter.count.return_value = 42
    summary = Message(role="system", content="<conversation_summary>old</conversation_summary>")
    prompt = Message(role="system", content="instructions")
    orphan = Message(role="tool", tool_call_id="missing", content="drop")
    current = Message(role="user", content=[ContentElement.from_image_url("https://example.com/image")])
    assembly = await ContextCompactor(ContextBudget(), token_counter=counter).compact_messages_async(
        [summary, prompt, orphan, current]
    )

    counter.count.assert_awaited_once_with([prompt, summary, current])
    assert assembly.messages == [prompt, summary, current]
    assert assembly.frame.prompt == [prompt]
    assert assembly.frame.history == [summary]
    assert assembly.tokens_before == assembly.tokens_after == 42
    assembly.messages[-1].content[0].image_url.url = "changed"
    assert current.content[0].image_url.url == "https://example.com/image"
    assert assembly.frame.current == [current]
    assembly.frame.prompt[0].content = "changed"
    assert prompt.content == assembly.messages[0].content == "instructions"


@pytest.mark.asyncio
async def test_usage_anchor_still_checks_full_input_before_accepting_frame():
    counter = AsyncMock(spec=ContextTokenCounter)
    counter.count.side_effect = [5, 31]
    messages = [Message(role="assistant", content="previous"), Message(role="user", content="next")]
    anchor = ContextUsageAnchor(message_count=1, total_tokens=10)
    assembly = await ContextCompactor(
        ContextBudget(), token_counter=counter, usage_anchor=anchor
    ).compact_messages_async(messages)

    assert [call.args[0] for call in counter.count.await_args_list] == [messages[1:], messages]
    assert assembly.tokens_before == 15
    assert assembly.tokens_after == 31


@pytest.mark.asyncio
async def test_section_counts_are_opt_in_and_keep_provider_semantics():
    api = FakeRunnerAPIProxy()
    api.count_tokens = AsyncMock(side_effect=[100, 11, 7, 22, 33, 44])
    counter = HostContextTokenCounter(api, "model-1")
    assembly = await ContextCompactor(ContextBudget(), token_counter=counter).compact_async(
        prompt_messages=[Message(role="system", content="instructions")],
        history_messages=[Message(role="assistant", content="previous answer")],
        rag_messages=[Message(role="user", content="retrieval")],
        current_messages=[Message(role="user", content="question")],
    )
    api.count_tokens.assert_awaited_once()
    assert assembly.tokens_after == 100
    assert assembly.diagnostics is not None
    assert assembly.diagnostics.history_tokens is None

    details = await assembly.count_token_breakdown(counter)
    assert [[m.content for m in call.kwargs["messages"]] for call in api.count_tokens.await_args_list[1:]] == [
        ["instructions"],
        [],
        ["previous answer"],
        ["retrieval"],
        ["question"],
    ]
    assert details.tokens_after == 100
    assert details.prompt_tokens == 11
    assert details.summary_tokens == 7  # The provider may count framing even for an empty section.
    assert details.history_tokens == 22
    assert details.rag_tokens == 33
    assert details.current_tokens == 44
    assert await assembly.count_token_breakdown(counter) == details
    assert api.count_tokens.await_count == 6


@pytest.mark.asyncio
async def test_recent_history_counts_whole_suffixes_with_one_framing_charge():
    history = [Message(role="user" if i % 2 == 0 else "assistant", content=str(i)) for i in range(128)]
    api = FakeRunnerAPIProxy()
    api.count_tokens = AsyncMock(side_effect=lambda messages, **kw: 10 + 2 * len(messages))
    counter = HostContextTokenCounter(api, "model", [{"name": "search"}])
    compactor = ContextCompactor(ContextBudget(), token_counter=counter)

    cut = await compactor._select_first_kept_index_async(history, 138)
    assert cut == 64
    assert api.count_tokens.await_count <= 8
    assert all(not call.kwargs["funcs"] for call in api.count_tokens.await_args_list)
