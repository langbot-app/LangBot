"""Listener, invocation isolation and tool discovery in the async Runner gateway."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from langbot_plugin.api.agent_tools import async_asset_gateway as gateway
from langbot_plugin.api.entities.builtin.runner import (
    AgentEventContext,
    AgentInput,
    AgentResources,
    AgentRunState,
    AgentRuntimeContext,
    AgentTrigger,
    DeliveryContext,
    RunnerContext,
)
from langbot_plugin.api.proxies.invocation import (
    bind_invocation,
    current_binding,
    current_config,
)
from langbot_plugin.entities.io.context import InstallationBinding


GATEWAY_CONFIG = {
    "asset_gateway_host": "127.0.0.1",
    "asset_gateway_port": 0,
    "asset_gateway_request_timeout": 5.0,
    "asset_gateway_token_ttl": 60.0,
}


def _binding(installation: str) -> InstallationBinding:
    return InstallationBinding(
        instance_uuid="instance-1",
        workspace_uuid="workspace-1",
        installation_uuid=installation,
        runtime_revision=1,
        artifact_digest="a" * 64,
    )


def _ctx(run_id: str) -> RunnerContext:
    return RunnerContext(
        run_id=run_id,
        trigger=AgentTrigger(type="message.received"),
        event=AgentEventContext(
            event_id=f"evt-{run_id}",
            event_type="message.received",
            source="host_adapter",
        ),
        input=AgentInput(text="hello"),
        delivery=DeliveryContext(surface="pipeline", supports_streaming=False),
        resources=AgentResources(),
        runtime=AgentRuntimeContext(),
        state=AgentRunState(),
        config={},
    )


async def test_listener_and_requests_are_tenant_free(monkeypatch):
    handler = object()
    owner = SimpleNamespace(_plugin_runtime_handler=handler)
    observed = []
    start_server = asyncio.start_server
    connected = gateway.Gateway.connected
    serve = gateway.Gateway.serve

    def observe(stage):
        observed.append((stage, current_binding(handler), current_config(handler)))

    async def observe_start(*args, **kwargs):
        observe("start")
        return await start_server(*args, **kwargs)

    def observe_connect(self, reader, writer):
        observe("connect")
        # The connection task must be isolated even if the callback acquires a binding.
        with bind_invocation(
            handler, config={"tenant": "callback"}, binding=_binding("callback")
        ):
            return connected(self, reader, writer)

    async def observe_serve(self, reader, writer):
        observe("serve")
        return await serve(self, reader, writer)

    monkeypatch.setattr(asyncio, "start_server", observe_start)
    monkeypatch.setattr(gateway.Gateway, "connected", observe_connect)
    monkeypatch.setattr(gateway.Gateway, "serve", observe_serve)
    with bind_invocation(handler, config={"tenant": "a"}, binding=_binding("a")):
        a = await gateway.register_assets(owner, object(), _ctx("a"), GATEWAY_CONFIG)
    with bind_invocation(handler, config={"tenant": "b"}, binding=_binding("b")):
        b = await gateway.register_assets(owner, object(), _ctx("b"), GATEWAY_CONFIG)
        try:
            assert a.gateway is b.gateway
            await a.stop()
            assert owner._asset_gateway_pool
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.get(b.endpoint + "/healthz")
            assert response.json() == {"ok": True}
            assert observed == [
                (stage, None, None) for stage in ("start", "connect", "serve")
            ]
            assert current_binding(handler) == _binding("b")
        finally:
            await b.stop()
    assert not owner._asset_gateway_pool


@pytest.mark.parametrize("workflow_outputs", [True, False])
async def test_gateway_discovery_and_call_context(workflow_outputs):
    handler = object()
    owner = SimpleNamespace(_plugin_runtime_handler=handler)
    seen = []

    async def call_tool(name, arguments):
        seen.append((current_binding(handler), current_config(handler)))
        return {"content": [{"type": "text", "text": "ok"}]}

    with bind_invocation(handler, config={"tenant": "a"}, binding=_binding("a")):
        registration = await gateway.register_assets(
            owner,
            object(),
            _ctx("a"),
            GATEWAY_CONFIG,
            workflow_outputs=workflow_outputs,
        )
        registration.tools.call_mcp_tool = call_tool
        try:
            async with httpx.AsyncClient(trust_env=False) as client:

                async def request(method, header="", argument=""):
                    params = (
                        {"name": "demo_tool", "arguments": {"run_token": argument}}
                        if method == "tools/call"
                        else {}
                    )
                    response = await client.post(
                        registration.http_mcp_endpoint,
                        headers={"Authorization": f"Bearer {header}"} if header else {},
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": method,
                            "params": params,
                        },
                    )
                    response.raise_for_status()
                    return response.json()

                catalog = await request("tools/list")
                names = {t["name"] for t in catalog["result"]["tools"]}
                assert ("deliver_output_bytes" in names) == workflow_outputs
                assert "langbot_call_workspace_operation" in names
                scoped = await request("tools/list", registration.token)
                scoped_names = {t["name"] for t in scoped["result"]["tools"]}
                assert "langbot_list_assets" in scoped_names
                assert "langbot_call_workspace_operation" not in scoped_names
                listed = await request("tools/list", "unknown")
                assert ("error" in listed) == workflow_outputs
                invalid = await request("tools/call", argument="unknown")
                assert invalid["result"]["isError"]
                assert not seen
                valid = await request(
                    "tools/call", registration.token, registration.token
                )
                assert valid["result"]["content"][0]["text"] == "ok"
                assert seen == [(_binding("a"), {"tenant": "a"})]
                mismatch = await request("tools/call", "unknown", registration.token)
                assert bool(mismatch["result"].get("isError")) == workflow_outputs
                assert len(seen) == (1 if workflow_outputs else 2)
        finally:
            await registration.stop()


async def test_close_unclaimed_listener_when_invocation_ends(monkeypatch):
    handler = object()
    owner = SimpleNamespace(_plugin_runtime_handler=handler)
    started = asyncio.Event()
    release = asyncio.Event()
    servers = []
    create = gateway._create_tenant_free_listener

    async def pause_after_bind(*args):
        servers.append(await create(*args))
        started.set()
        await release.wait()
        return servers[0]

    monkeypatch.setattr(gateway, "_create_tenant_free_listener", pause_after_bind)
    with bind_invocation(handler):
        task = asyncio.create_task(
            gateway.register_assets(owner, object(), _ctx("a"), GATEWAY_CONFIG)
        )
        await asyncio.wait_for(started.wait(), 5)
    release.set()
    with pytest.raises(RuntimeError, match="invocation has ended"):
        await task
    assert not servers[0].is_serving()
    assert not owner._asset_gateway_pool
