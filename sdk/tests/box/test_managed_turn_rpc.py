"""Managed turn ownership over the authenticated Box control connection."""

import asyncio
from contextlib import asynccontextmanager
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestServer as HTTPTestServer
import e2b
import pytest
import websockets

from langbot_plugin.box.actions import LangBotToBoxAction
from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.errors import BoxError, BoxRuntimeCompatibilityError
from langbot_plugin.box.models import BoxSpec, E2BConnectionConfig
from langbot_plugin.box.security import BOX_CONTROL_TOKEN_HEADER, BOX_INSTANCE_HEADER
from langbot_plugin.box.server import create_app
from langbot_plugin.runtime.io.connections.ws import WebSocketConnection
from langbot_plugin.runtime.io.handler import Handler
from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV

from . import test_opensandbox_capacity
from .test_opensandbox_capacity import wait_until

from .test_admission import _context, _grant
from .test_managed_e2b_recovery import _CONTROL_TOKEN, _Provider, _start, _stop

platform_cloud = test_opensandbox_capacity.cloud
account = test_opensandbox_capacity.account

_LOG = logging.getLogger(__name__)
_TURN = "a" * 32
_PEER = "b" * 32
_INIT = {
    "initialized": True,
    "network_workspace": True,
    "directory_archive": True,
    "artifact_cache_preflight": True,
}


def _spec():
    return BoxSpec(
        session_id="global",
        backend="e2b",
        managed_turn_id=_TURN,
        credential_source="workspace",
        e2b_config=E2BConnectionConfig(api_key="workspace-test-key"),
    )


@pytest.mark.parametrize("ack", [None, False, 1, "true", True])
async def test_only_an_explicit_init_ack_adds_the_turn_to_create(ack):
    client = ActionRPCBoxClient(_LOG)
    response = dict(_INIT)
    if ack is not None:
        response["managed_turn_release"] = ack
    call = AsyncMock(return_value=response)
    client.set_handler(SimpleNamespace(call_action=call))
    await client.init({})
    await client.create_session(_spec(), _context())
    action, payload = call.await_args.args
    assert action is LangBotToBoxAction.CREATE_SESSION
    if ack is True:
        assert payload["managed_turn_id"] == _TURN
    else:
        # Legacy peers reject unknown fields, including explicit nulls.
        assert "managed_turn_id" not in payload
    await client.create_session(BoxSpec(session_id="global"), _context())
    assert "managed_turn_id" not in call.await_args.args[1]


async def test_late_or_failed_init_cannot_opt_in_another_connection():
    client = ActionRPCBoxClient(_LOG)
    started, reply = asyncio.Event(), asyncio.Event()

    async def old_init(*args, **kwargs):
        started.set()
        await reply.wait()
        return {**_INIT, "managed_turn_release": True}

    client.set_handler(SimpleNamespace(call_action=old_init))
    late = asyncio.create_task(client.init({}))
    await asyncio.wait_for(started.wait(), timeout=2)
    new_call = AsyncMock(return_value=_INIT)
    client.set_handler(SimpleNamespace(call_action=new_call))
    await client.init({})
    reply.set()
    await late
    await client.create_session(_spec(), _context())
    assert "managed_turn_id" not in new_call.await_args.args[1]

    new_call.return_value = {**_INIT, "managed_turn_release": True}
    await client.init({})
    client.set_handler(SimpleNamespace(call_action=new_call))
    await client.create_session(_spec(), _context())
    assert "managed_turn_id" not in new_call.await_args.args[1]

    await client.init({})
    new_call.return_value = {"managed_turn_release": True}
    with pytest.raises(BoxRuntimeCompatibilityError):
        await client.init({})
    await client.create_session(_spec(), _context())
    assert "managed_turn_id" not in new_call.await_args.args[1]


@pytest.fixture
async def managed_rpc(tmp_path, monkeypatch):
    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / "box-transfers"))
    monkeypatch.delenv("E2B_DEBUG", raising=False)
    provider = _Provider(monkeypatch)
    paused = asyncio.Queue()

    async def pause(sandbox_id, **kwargs):
        provider.rows[sandbox_id].state = e2b.SandboxState.PAUSED
        paused.put_nowait(sandbox_id)
        return True

    monkeypatch.setattr(e2b.AsyncSandbox, "pause", pause)
    runtime = await _start(tmp_path / "runtime")
    context = _context(generation=2)
    try:
        async with _rpc_client(runtime, context, tmp_path) as client:
            await client.upsert_sandbox_admission_grant(_grant(context))
            yield client, context, paused, provider
    finally:
        await _stop(runtime)


@asynccontextmanager
async def _rpc_client(runtime, context, tmp_path):
    app = create_app(
        runtime,
        control_token=_CONTROL_TOKEN,
        trusted_instance_uuid=context.instance_uuid,
    )
    async with HTTPTestServer(app, host="127.0.0.1") as server:
        async with websockets.connect(
            str(server.make_url("/rpc/ws")).replace("http://", "ws://", 1),
            additional_headers={
                BOX_CONTROL_TOKEN_HEADER: _CONTROL_TOKEN,
                BOX_INSTANCE_HEADER: context.instance_uuid,
            },
            proxy=None,
        ) as websocket:
            handler = Handler(
                WebSocketConnection(websocket), file_storage_dir=tmp_path / "core"
            )
            task = asyncio.create_task(handler.run())
            try:
                client = ActionRPCBoxClient(_LOG)
                client.set_handler(handler)
                await client.init({"managed_turn_idle_sec": 0})
                yield client
            finally:
                await handler.close()
                await asyncio.gather(task, return_exceptions=True)


async def test_managed_rpc_releases_only_the_last_registered_turn(managed_rpc):
    client, context, paused, provider = managed_rpc
    created = await client.create_session(_spec(), context)
    assert created["session_id"] == "global"
    assert created["managed_turn_tracked"] is True
    generation = created["session_generation"]
    current = await client.get_session("global", context)
    assert current["managed_turn_supported"] is True
    assert "managed_turn_id" not in current and "_e2b_managed_owner" not in current
    assert not await client.finish_managed_turn("global", generation, _PEER, context)
    assert await client.retain_managed_turn("global", generation, _PEER, context)
    assert await client.finish_managed_turn("global", generation, _TURN, context)
    assert not await client.finish_managed_turn("global", generation, _TURN, context)
    assert paused.empty()
    assert await client.finish_managed_turn("global", generation, _PEER, context)
    assert (
        await asyncio.wait_for(paused.get(), timeout=2)
        == provider.created[0].sandbox_id
    )
    assert len(provider.created) == 1


async def test_managed_rpc_disabled_runtime_keeps_legacy_session(managed_rpc):
    client, context, paused, _ = managed_rpc
    await client.init({"managed_turn_idle_sec": -1})
    created = await client.create_session(_spec(), context)
    assert "managed_turn_tracked" not in created
    assert "managed_turn_supported" not in created
    assert paused.empty()


@pytest.mark.parametrize("operation", ["retain_managed_turn", "finish_managed_turn"])
async def test_managed_rpc_checks_admission_placement_session_and_turn(
    managed_rpc, operation
):
    client, context, paused, provider = managed_rpc
    session = await client.create_session(_spec(), context)
    generation = session["session_generation"]
    action = getattr(client, operation)
    for invalid in (
        None,
        context.model_copy(update={"instance_uuid": "other-instance"}),
        _context(workspace="without-grant"),
        _context(generation=1),
    ):
        with pytest.raises(BoxError):
            await action("global", generation, _TURN, invalid)
    with pytest.raises(BoxError, match="runtime-owned"):
        await action("other-session", generation, _TURN, context)
    with pytest.raises(BoxError, match="Invalid managed turn ID"):
        await action("global", generation, "invalid", context)
    assert not await action("global", "c" * 32, _TURN, context)

    other = _context(workspace="workspace-b")
    await client.upsert_sandbox_admission_grant(_grant(other))
    second = await client.create_session(_spec(), other)
    assert second["session_generation"] != generation
    assert not await action("global", generation, _TURN, other)
    assert paused.empty()
    assert await client.finish_managed_turn("global", generation, _TURN, context)
    assert (
        await asyncio.wait_for(paused.get(), timeout=2)
        == provider.created[0].sandbox_id
    )
    assert provider.created[1].state == e2b.SandboxState.RUNNING


async def test_platform_rpc_finishes_turn_and_resumes_same_allocation(
    platform_cloud, tmp_path, monkeypatch
):
    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / "transfers"))
    cloud = platform_cloud
    context = cloud.contexts[0]
    async with _rpc_client(cloud.runtime, context, tmp_path) as client:
        spec = cloud.spec.model_copy(update={"session_id": "global"})
        row = await client.create_session(spec, context)
        generation = row["session_generation"]
        assert row["managed_turn_tracked"]
        assert await client.finish_managed_turn("global", generation, _TURN, context)
        await wait_until(lambda: bool(cloud.runtime._paused_session_ids))
        resumed = await client.create_session(
            spec.model_copy(update={"managed_turn_id": _PEER}), context
        )
        assert resumed["session_generation"] == generation and len(cloud.opened) == 1


async def test_renewal_requires_live_receipt_and_cannot_reacquire(managed_rpc):
    client, context, _, _ = managed_rpc
    assert "managed_turn_lease" in client.capabilities
    session = await client.create_session(_spec(), context, managed_turn_lease_sec=120)
    generation = session["session_generation"]

    async def renew(token):
        return await client.renew_managed_turn(
            "global", generation, token, context, managed_turn_lease_sec=120
        )

    assert await renew(_TURN)
    assert not await renew(_PEER)
    assert await client.retain_managed_turn(
        "global", generation, _PEER, context, managed_turn_lease_sec=120
    )
    assert await renew(_PEER)
    assert await client.finish_managed_turn("global", generation, _TURN, context)
    assert not await renew(_TURN)
    assert await renew(_PEER)
    assert await client.finish_managed_turn("global", generation, _PEER, context)


async def test_conditional_delete_over_authenticated_rpc(managed_rpc):
    client, context, _, _ = managed_rpc
    assert "conditional_session_delete" in client.capabilities
    old = await client.create_session(_spec(), context)
    await client.delete_session_generation(
        "global", old["session_generation"], action_context=context
    )
    current = await client.create_session(_spec(), context)
    assert current["session_generation"] != old["session_generation"]
    with pytest.raises(BoxError):
        await client.delete_session_generation(
            "global", old["session_generation"], action_context=context
        )
    assert (await client.get_session("global", context))[
        "session_generation"
    ] == current["session_generation"]


async def test_no_generation_or_lease_fallback_on_legacy_rpc():
    client = ActionRPCBoxClient(_LOG)
    call = AsyncMock(return_value={**_INIT, "managed_turn_release": True})
    client.set_handler(SimpleNamespace(call_action=call))
    await client.init({})
    await client.create_session(_spec(), _context(), managed_turn_lease_sec=120)
    assert "managed_turn_lease_sec" not in call.await_args.args[1]
    call.reset_mock()
    with pytest.raises(BoxRuntimeCompatibilityError):
        await client.delete_session_generation("global", "g", action_context=_context())
    with pytest.raises(BoxRuntimeCompatibilityError):
        await client.renew_managed_turn(
            "global", "g", _TURN, _context(), managed_turn_lease_sec=120
        )
    call.assert_not_called()
