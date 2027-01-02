"""Media selected for a model request must survive history and tool-result budgeting."""

import json
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message

from pkg.agent_core import LangBotToolExecutor
from pkg.context_pipeline import ContextAssembler, sanitize_provider_messages
from tests.test_runner import FakeRunnerAPIProxy, make_context


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [128, 1024])
async def test_pdf_recovery_never_replaces_the_document_with_a_metadata_prefix(budget):
    reader = "langbot_read_input_attachment"
    executor = LangBotToolExecutor(FakeRunnerAPIProxy(), {reader}, max_result_chars=budget)
    result = {
        "artifact": {"ref": "att-1", "name": "report.pdf", "mime_type": "application/pdf"},
        "mode": "text",
        "page_start": 1,
        "page_end": 1,
        "notice": "No layout or images",
        "text": "[Page 1]\nOnly the PDF contains this sentence.",
    }
    executor.local_tools[reader] = AsyncMock(return_value=[{"type": "text", "text": json.dumps(result)}])
    replacement = await executor.read_pdf_text("call-1", "att-1")
    if budget == 128:
        assert replacement is None
    else:
        assert replacement.tool_call_id == "call-1"
        assert json.loads(replacement.content) == result


@pytest.mark.asyncio
async def test_transcript_images_do_not_reappear_in_model_requests():
    api = FakeRunnerAPIProxy()
    ctx = make_context(history_available=True, input_text="Next question")
    old = ContentElement.from_image_url("https://example.com/old.png")
    text = ContentElement.from_text("Earlier question")
    mixed = Message(role="user", content=[old, text, ContentElement.from_image_base64("previous")])
    only_image = Message(role="user", content=[old])
    items = [
        {"event_id": "b", "content_json": only_image.model_dump()},
        {"event_id": "a", "content_json": mixed.model_dump()},
    ]
    api.history_page.return_value = {"items": items}
    frame = await ContextAssembler(api, ctx).load_frame()
    assert frame.history[0].content == [text]
    assert "reattach" in frame.history[1].content
    assert items[1]["content_json"] == mixed.model_dump()

    # Current, explicitly selected media traverses the shared sanitizer on every tool turn.
    selected = ContentElement.from_image_base64("current")
    messages = sanitize_provider_messages([*frame.to_messages(), Message(role="user", content=[selected])])
    assert messages[-1].content == [selected]
