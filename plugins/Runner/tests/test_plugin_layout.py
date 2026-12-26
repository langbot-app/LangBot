from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

from langbot_plugin.api.entities.builtin.runner import (
    AgentEventContext,
    AgentInput,
    AgentResources,
    AgentRunState,
    AgentRuntimeContext,
    AgentTrigger,
    DeliveryContext,
    InteractionSubmission,
    RunnerContext,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_runner_module(plugin_dir: str):
    for module_name in list(sys.modules):
        if module_name == "pkg" or module_name.startswith("pkg."):
            del sys.modules[module_name]

    plugin_root = ROOT / plugin_dir
    sys.path.insert(0, str(plugin_root))
    try:
        module_path = plugin_root / "components" / "runner" / "default.py"
        spec = importlib.util.spec_from_file_location(f"test_{plugin_dir.replace('-', '_')}_runner", module_path)
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(plugin_root))


def _native_ctx(
    config: dict,
    *,
    text: str = "hello native",
    conversation_state: dict | None = None,
    interaction: InteractionSubmission | None = None,
) -> RunnerContext:
    return RunnerContext(
        run_id="run_native",
        trigger=AgentTrigger(type="message.received"),
        event=AgentEventContext(event_id="evt_1", event_type="message.received", source="test"),
        input=AgentInput(text=text, interaction=interaction),
        delivery=DeliveryContext(surface="test"),
        resources=AgentResources(),
        state=AgentRunState(conversation=conversation_state or {}),
        runtime=AgentRuntimeContext(),
        config=config,
    )


def test_dify_runner_injects_langbot_asset_run_token(monkeypatch) -> None:
    module = _load_runner_module("dify-agent")
    calls = {}

    class FakeRegistration:
        token = "token_1"

        def stop(self):
            calls["stopped"] = True

    async def fake_register_assets(owner, api, ctx, config):
        assert owner is runner
        calls.update(
            host=config["asset_gateway_host"],
            port=config["asset_gateway_port"],
            request_timeout=config["asset_gateway_request_timeout"],
            api=api,
            ctx=ctx,
            ttl_seconds=config["asset_gateway_token_ttl"],
        )
        return FakeRegistration()

    runner = object.__new__(module.DefaultRunner)
    runner.get_run_api = lambda ctx: "run-api"
    ctx = types.SimpleNamespace(adapter=types.SimpleNamespace(extra={"params": {"existing": "value"}}))

    monkeypatch.setattr(module, "register_assets", fake_register_assets)
    registration, inputs = asyncio.run(
        runner._prepare_dify_inputs(
            ctx,
            {
                "langbot_assets_enabled": True,
                "asset_gateway_host": "0.0.0.0",
                "asset_gateway_port": 8765,
                "asset_gateway_request_timeout": 12.0,
                "asset_gateway_token_ttl": 120.0,
                "asset_gateway_input_name": "langbot_asset_run_token",
            },
        )
    )

    assert isinstance(registration, FakeRegistration)
    assert inputs == {"existing": "value", "langbot_asset_run_token": "token_1"}
    assert ctx.adapter.extra == {"params": {"existing": "value"}}
    assert calls == {
        "host": "0.0.0.0",
        "port": 8765,
        "request_timeout": 12.0,
        "api": "run-api",
        "ctx": ctx,
        "ttl_seconds": 120.0,
    }

    registration.stop()
    assert calls["stopped"] is True


def test_dify_runner_only_reuses_dify_uuid_conversation_id() -> None:
    module = _load_runner_module("dify-agent")
    runner = object.__new__(module.DefaultRunner)

    ctx = types.SimpleNamespace(
        state=types.SimpleNamespace(
            conversation={
                "external.conversation_id": "550e8400-e29b-41d4-a716-446655440000",
            },
        ),
        conversation=types.SimpleNamespace(conversation_id="person_websocket_local_session"),
    )
    assert runner._get_external_conversation_id(ctx) == "550e8400-e29b-41d4-a716-446655440000"

    ctx.state.conversation = {}
    assert runner._get_external_conversation_id(ctx) == ""

    ctx.state.conversation = {"external.conversation_id": "person_websocket_local_session"}
    assert runner._get_external_conversation_id(ctx) == ""


def test_coze_runner_ignores_host_seeded_local_conversation_id() -> None:
    module = _load_runner_module("coze-agent")
    runner = object.__new__(module.DefaultRunner)

    ctx = types.SimpleNamespace(
        state=types.SimpleNamespace(
            conversation={"external.conversation_id": "person_session-230e2c91"},
        ),
        conversation=types.SimpleNamespace(
            conversation_id="person_session-230e2c91",
            session_id="person_session-230e2c91",
        ),
    )
    assert runner._get_external_conversation_id(ctx) is None

    # Pre-reset conversation_id may differ from reset-stable session_id; both are local.
    ctx.state.conversation = {"external.conversation_id": "person_session-stable"}
    ctx.conversation = types.SimpleNamespace(
        conversation_id="person_session-ephemeral",
        session_id="person_session-stable",
    )
    assert runner._get_external_conversation_id(ctx) is None

    ctx.state.conversation = {"external.conversation_id": "coze-conv-123"}
    assert runner._get_external_conversation_id(ctx) == "coze-conv-123"


def test_multimodal_runners_decode_data_url_attachments_and_derive_from_contents() -> None:
    for plugin_dir in ("dify-agent",):
        module = _load_runner_module(plugin_dir)

        assert module._decode_content("data:text/plain;base64,aGk=") == b"hi"

        attachments = module._attachments_from_contents(
            [
                {
                    "type": "file_base64",
                    "file_base64": "data:text/plain;base64,aGk=",
                    "file_name": "hello.txt",
                }
            ]
        )

        assert attachments == [
            {
                "type": "file",
                "name": "hello.txt",
                "content": "data:text/plain;base64,aGk=",
                "content_type": "text/plain",
            }
        ]


def test_external_runner_usage_normalizers_preserve_provider_usage() -> None:
    dify = _load_runner_module("dify-agent")
    assert dify._usage_from_payload(
        {
            "metadata": {
                "usage": {
                    "prompt_tokens": 13,
                    "completion_tokens": 5,
                    "total_tokens": 18,
                    "total_price": "0.0001",
                }
            }
        }
    ) == {
        "prompt_tokens": 13,
        "completion_tokens": 5,
        "total_tokens": 18,
        "total_price": "0.0001",
    }


def test_runners_use_protocol_v1_actor_fields_for_user_identity() -> None:
    from langbot_plugin.api.entities.builtin.runner import (
        ActorContext,
        AgentEventContext,
        AgentInput,
        AgentResources,
        AgentRuntimeContext,
        AgentTrigger,
        DeliveryContext,
        RunnerContext,
    )

    ctx = RunnerContext(
        run_id="run_1",
        trigger=AgentTrigger(type="message.received"),
        event=AgentEventContext(
            event_id="evt_1",
            event_type="message.received",
            source="host_adapter",
        ),
        input=AgentInput(text="hello"),
        delivery=DeliveryContext(surface="pipeline"),
        resources=AgentResources(),
        runtime=AgentRuntimeContext(),
        actor=ActorContext(actor_type="user", actor_id="user_1"),
    )

    for plugin_dir, method_name in {
        "dify-agent": "_get_user_tag",
        "n8n-agent": "_get_user_tag",
    }.items():
        module = _load_runner_module(plugin_dir)
        runner = object.__new__(module.DefaultRunner)
        assert getattr(runner, method_name)(ctx) == "user_user_1"
