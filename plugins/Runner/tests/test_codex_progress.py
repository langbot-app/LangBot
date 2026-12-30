"""Codex progress under independent app-server and Runner consumption rates."""

import asyncio
import importlib
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.asyncio


@pytest.fixture
def native(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "codex-agent"))
    for name in list(sys.modules):
        if name == "pkg" or name.startswith("pkg."):
            monkeypatch.delitem(sys.modules, name)
    return importlib.import_module("pkg.native_cli")


def client(native, streaming=True):
    return native._CodexAppServerClient(None, streaming=streaming, approval_grant=None, approval_policy=None)


async def message(c, text, phase="commentary", *, item_id=None):
    item = {"type": "agentMessage", "id": item_id or str(len(c.items))}
    await c.handle_notification({"method": "item/started", "params": {"item": item}})
    await c.handle_notification({"method": "item/agentMessage/delta", "params": {"delta": text}})
    await c.handle_notification(
        {"method": "item/completed", "params": {"item": {**item, "text": text, "phase": phase}}}
    )


async def drain(c):
    events = [e async for e in c.drain_events_until_done()]
    chunks = [e["data"]["chunk"] for e in events]
    assert [e["sequence"] for e in events] == [ch["msg_sequence"] for ch in chunks] == list(range(1, len(events) + 1))
    return chunks


async def test_progress_backlog_preserves_first_and_replaces_with_authoritative_final(native):
    c = client(native)
    await c.handle_notification({"method": "turn/started"})
    parts = [f"步骤 {i}\n" for i in range(128)]
    for part in parts:
        await message(c, part)
    await message(c, parts[-1], "final_answer", item_id="last")
    await message(c, "duplicate", "final_answer", item_id="last")
    assert c.events.qsize() == 3
    first, rest, final = await drain(c)
    assert first["content"] == first["all_content"] == parts[0]
    assert rest["content"] == "".join(parts[1:])
    assert rest["all_content"] == "".join(parts)
    assert final["content"] == final["all_content"] == parts[-1]
    assert final["is_final"] and c.final_parts == [parts[-1]]


async def test_no_waiting_or_mutation_for_live_reader(native):
    c = client(native)
    stream = c.drain_events_until_done()
    chunks = []
    for part in "ABC":
        await message(c, part)
        chunks.append((await asyncio.wait_for(anext(stream), timeout=2))["data"]["chunk"])
    c.finish_turn()
    assert [ch["content"] for ch in chunks] == list("ABC")
    assert [ch["all_content"] for ch in chunks] == ["A", "AB", "ABC"]
    assert [e async for e in stream] == []


async def test_progress_does_not_cross_tools_approvals_or_untagged_messages(native):
    c = client(native)
    for part in "ABC":
        await message(c, part)
    await c.handle_notification({"method": "item/started", "params": {"item": {"type": "commandExecution"}}})
    await message(c, "D")
    c.respond = AsyncMock()
    await c.handle_server_request({"id": 1, "method": "item/permissions/requestApproval", "params": {}})
    c.respond.assert_awaited_once()
    await message(c, "E")
    await message(c, "F", None)
    await c.handle_legacy_event({"type": "agent_message", "message": "G"})
    await message(c, "H")
    await message(c, "I")
    c.finish_turn()
    chunks = await drain(c)
    assert [ch["content"] for ch in chunks] == ["A", "BC", "D", "E", "F", "G", "HI"]
    assert chunks[-1]["all_content"] == "".join(c.final_parts) == "ABCDEFGHI"
    assert not c.final_chunk_emitted


async def test_interruption_drains_progress_then_propagates_failure(native):
    c = client(native)
    for part in "ABC":
        await message(c, part)
    await c.handle_notification({"method": "turn/completed", "params": {"turn": {"status": "interrupted"}}})
    chunks = []
    with pytest.raises(native.NativeCliError, match="interrupted"):
        async for event in c.drain_events_until_done():
            chunks.append(event["data"]["chunk"])
    assert chunks[-1]["all_content"] == "ABC"
    assert not any(ch.get("is_final") for ch in chunks)


async def test_coalescing_does_not_create_oversized_unicode_frames(native):
    c = client(native)
    for i in range(6):
        await message(c, chr(0x1F600 + i) * 10000)
    c.finish_turn()
    chunks = await drain(c)
    assert all(len(json.dumps(chunk)) < 1024 * 1024 for chunk in chunks)
    assert "".join(ch["content"] for ch in chunks) == chunks[-1]["all_content"] == "".join(c.final_parts)


async def test_non_streaming_only_retains_final_text(native):
    c = client(native, streaming=False)
    for part in "ABC":
        await message(c, part)
    await message(c, "done", "final_answer")
    c.finish_turn()
    assert await drain(c) == []
    assert c.final_parts == ["done"]
