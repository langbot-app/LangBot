"""Opt-in decoding must preserve the bidirectional action protocol."""

import asyncio
import json

import pytest

from langbot_plugin.entities.io.actions.enums import CommonAction
from langbot_plugin.entities.io.context import InstallationBinding
from langbot_plugin.entities.io.req import ActionRequest
from langbot_plugin.entities.io.resp import ActionResponse
from langbot_plugin.runtime.io import handler as rpc
from tests.helpers.protocol import ProtocolConnection, ProtocolSession


@pytest.mark.parametrize(
    "enabled,extra,text,offload",
    [
        (False, 0, "a", True),
        (True, 0, "a", False),
        (True, 1, "a", True),
        (True, 0, "é", True),
    ],
)
async def test_decode_and_validation_share_the_wire_limit(
    monkeypatch, enabled, extra, text, offload
):
    conn = ProtocolConnection()
    handler = rpc.Handler(conn)
    if enabled:
        handler.inline_small_messages = True
    handler.actions["echo"] = ActionResponse.success
    jobs = []
    submit = rpc.run_blocking_with_backpressure

    async def track(fn, *args, **kwargs):
        jobs.append(fn)
        return await submit(fn, *args, **kwargs)

    monkeypatch.setattr(rpc, "run_blocking_with_backpressure", track)
    # Both peers can own sequence 1 at the same time.
    reply = asyncio.get_running_loop().create_future()
    handler.resp_waiters[1] = reply
    async with ProtocolSession(handler):
        for fields in (
            {"action": "echo", "data": {"request": text}},
            {"code": 0, "message": "ok", "data": {"reply": text}},
        ):
            raw = json.dumps({"seq_id": 1, **fields}, ensure_ascii=False)
            if text.isascii():
                raw = raw.ljust(rpc._INLINE_MESSAGE_BYTES + extra)
            conn.incoming.put_nowait(raw)
        assert (await asyncio.wait_for(reply, 2)).data == {"reply": text}
        [response] = await conn.sent_messages()
        assert response["data"] == {"request": text}

    assert jobs.count(json.loads) == (2 if offload else 0)
    assert jobs.count(ActionRequest.model_validate) == int(offload)
    assert jobs.count(ActionResponse.model_validate) == int(offload)


async def test_malformed_burst_yields_and_recovers():
    conn = ProtocolConnection()
    handler = rpc.Handler(conn)
    handler.inline_small_messages = True
    handler.actions["echo"] = ActionResponse.success
    count = 12
    for _ in range(count):
        conn.incoming.put_nowait("{")

    async with ProtocolSession(handler) as session:
        # The ready queue has no natural suspension until the backlog drains.
        await asyncio.sleep(0)
        assert conn.incoming.qsize() == count - 1
        conn.incoming.put_nowait("[" * 1500 + "]" * 1500)
        response = await session.request("echo", {"ok": True})
        assert response["data"] == {"ok": True}


async def test_inline_validation_rejects_invalid_requests_and_ignores_bad_replies():
    conn = ProtocolConnection()
    handler = rpc.Handler(conn)
    handler.inline_small_messages = True
    handler.actions["echo"] = ActionResponse.success
    reply = asyncio.get_running_loop().create_future()
    handler.resp_waiters[1] = reply
    async with ProtocolSession(handler):
        conn.incoming.put_nowait('{"seq_id":2,"action":"echo","data":{},"context":{}}')
        await conn.send_peer_response(True, data={"invalid": True})
        conn.incoming.put_nowait('{"seq_id":1,"code":0,"message":"ok","data":[]}')
        await conn.send_peer_response(1, data={"ok": True})
        assert (await asyncio.wait_for(reply, 2)).data == {"ok": True}
        [error] = await conn.sent_messages()
        assert error["seq_id"] == 2
        assert error["code"] != 0


@pytest.mark.parametrize("revision", [1, 2])
async def test_early_cancel_only_stops_the_matching_installation(monkeypatch, revision):
    conn = ProtocolConnection()
    handler = rpc.Handler(conn, cancel_active_tasks_on_close=True)
    handler.inline_small_messages = True
    binding = InstallationBinding(
        instance_uuid="instance",
        workspace_uuid="workspace",
        installation_uuid="installation",
        runtime_revision=1,
        artifact_digest="a" * 64,
    )
    validating, release = asyncio.Event(), asyncio.Event()
    invoked = []
    validate = handler._validate_message_model

    async def delayed(model, payload, **kwargs):
        if model is ActionRequest and payload["seq_id"] == 1:
            validating.set()
            await release.wait()
        return await validate(model, payload, **kwargs)

    async def work(data):
        invoked.append(handler.current_action_context)
        return ActionResponse.success({})

    monkeypatch.setattr(handler, "_validate_message_model", delayed)
    handler.actions["work"] = work
    async with ProtocolSession(handler) as session:
        await conn.send_peer_request(
            "work", {"body": "x" * rpc._INLINE_MESSAGE_BYTES}, action_context=binding
        )
        await asyncio.wait_for(validating.wait(), 2)
        target = handler._action_tasks_by_seq[1]
        reply = await session.request(
            CommonAction.CANCEL_ACTION.value,
            {"seq_id": 1},
            seq_id=2,
            action_context=binding.model_copy(update={"runtime_revision": revision}),
        )
        assert reply["code"] == 0
        release.set()
        if revision == 1:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(target, 2)
            assert not invoked
        else:
            await asyncio.wait_for(target, 2)
            assert invoked == [binding]
        assert not handler._pending_action_cancellations


async def test_cancel_after_completion_before_done_callback(monkeypatch):
    conn = ProtocolConnection()
    handler = rpc.Handler(conn)
    handler.inline_small_messages = True
    handler.actions["echo"] = ActionResponse.success
    finished = asyncio.Event()
    cleanup = handler._action_task_done

    def hold_cleanup(task, seq_id):
        if seq_id == 1:
            finished.set()
        else:
            cleanup(task, seq_id)

    monkeypatch.setattr(handler, "_action_task_done", hold_cleanup)
    async with ProtocolSession(handler) as session:
        await conn.send_peer_request("echo")
        await asyncio.wait_for(finished.wait(), 2)
        target = handler._action_tasks_by_seq[1]
        assert target.done()
        reply = await session.request(
            CommonAction.CANCEL_ACTION.value, {"seq_id": 1}, seq_id=2
        )
        assert reply["data"] == {"cancelled": False}
        cleanup(target, 1)
        assert target not in handler._pending_action_cancellations
        assert 1 not in handler._action_tasks_by_seq
