from __future__ import annotations

import runpy
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from langbot_plugin.cli.commands import gencomponent


def _write_plugin_manifest(path):
    (path / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "v1",
                "kind": "Plugin",
                "metadata": {
                    "author": "tester",
                    "name": "demo",
                    "label": {"en_US": "Demo"},
                    "version": "0.1.0",
                },
                "spec": {"components": {}},
                "execution": {"python": {"path": "main.py", "attr": "Demo"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def test_generate_component_requires_plugin_root(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    gencomponent.generate_component_process("Command")

    assert "!!" in capsys.readouterr().out


def test_generate_component_reports_unknown_component(tmp_path, monkeypatch, capsys):
    _write_plugin_manifest(tmp_path)
    monkeypatch.chdir(tmp_path)

    gencomponent.generate_component_process("Nope")

    output = capsys.readouterr().out
    assert "!!" in output
    assert "Command" in output


def test_generate_command_component_creates_files_and_updates_manifest(
    tmp_path, monkeypatch
):
    _write_plugin_manifest(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gencomponent, "cli_print", lambda *args: None)
    monkeypatch.setattr(
        gencomponent,
        "input_form_values",
        lambda fields: {
            "cmd_name": "hello",
            "cmd_description": "Say hello",
        },
    )

    gencomponent.generate_component_process("Command")

    assert (tmp_path / "components" / "__init__.py").is_file()
    assert (tmp_path / "components" / "commands" / "__init__.py").is_file()
    assert (tmp_path / "components" / "commands" / "hello.yaml").is_file()
    assert (tmp_path / "components" / "commands" / "hello.py").is_file()
    manifest = yaml.safe_load((tmp_path / "manifest.yaml").read_text())
    assert manifest["spec"]["components"]["Command"] == {
        "fromDirs": [{"path": "components/commands/"}]
    }


def test_generate_page_component_with_page_ui(tmp_path, monkeypatch):
    from langbot_plugin.api.definition.components.page import Page
    from langbot_plugin.utils.discover.engine import ComponentDiscoveryEngine

    _write_plugin_manifest(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gencomponent, "cli_print", lambda *args: None)
    monkeypatch.setattr(
        gencomponent,
        "input_form_values",
        lambda fields: {"page_name": "settings"},
    )

    gencomponent.generate_component_process("Page")

    assert not (tmp_path / "components" / "__init__.py").exists()
    assert not (tmp_path / "components" / "pages" / "__init__.py").exists()
    manifest = yaml.safe_load((tmp_path / "manifest.yaml").read_text())
    [component] = ComponentDiscoveryEngine().load_blueprint_comp_group(
        manifest["spec"]["components"]["Page"]
    )
    assert issubclass(component.get_python_component_class(), Page)
    html = (tmp_path / "components" / "pages" / component.spec["path"]).read_text(
        encoding="utf-8"
    )
    assert 'href="/api/v1/plugins/_sdk/page-ui.css"' in html
    assert 'src="/api/v1/plugins/_sdk/page-sdk.js"' in html
    assert 'class="lb-page"' in html


def test_page_scaffold_preserves_existing_handler(tmp_path, monkeypatch):
    _write_plugin_manifest(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        gencomponent, "input_form_values", lambda fields: {"page_name": "settings"}
    )
    pages = tmp_path / "components" / "pages"
    pages.mkdir(parents=True)
    handler = pages / "settings.py"
    handler.write_text("# existing handler")

    with pytest.raises(SystemExit, match="settings.py"):
        gencomponent.generate_component_process("Page")

    assert handler.read_text() == "# existing handler"
    assert list(pages.iterdir()) == [handler]


def test_generate_webhook_component_is_discoverable(tmp_path, monkeypatch):
    from langbot_plugin.utils.discover.engine import ComponentDiscoveryEngine

    _write_plugin_manifest(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gencomponent, "cli_print", lambda *args: None)
    monkeypatch.setattr(
        gencomponent,
        "input_form_values",
        lambda fields: {
            "webhook_name": "order_paid",
            "webhook_description": "Order events",
        },
    )

    gencomponent.generate_component_process("Webhook")

    manifest = yaml.safe_load((tmp_path / "manifest.yaml").read_text())
    [component] = ComponentDiscoveryEngine().load_blueprint_comp_group(
        manifest["spec"]["components"]["Webhook"]
    )
    assert component.kind == "Webhook"
    assert component.metadata.name == "order_paid"
    source = (tmp_path / "components" / "webhooks" / "order_paid.py").read_text()
    compile(source, "order_paid.py", "exec")
    assert "class OrderPaidWebhook(Webhook):" in source


@pytest.fixture
def generated_runner(tmp_path, monkeypatch):
    from langbot_plugin.api.entities.builtin.runner import RunnerContext
    from langbot_plugin.utils.discover.engine import ComponentDiscoveryEngine

    _write_plugin_manifest(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        gencomponent,
        "input_form_values",
        lambda fields: {"runner_name": "answer", "runner_description": "Answer a turn"},
    )
    gencomponent.generate_component_process("Runner")
    component = ComponentDiscoveryEngine().load_component_manifest(
        "components/runner/answer.yaml"
    )
    assert component is not None
    runner = runpy.run_path("components/runner/answer.py")[
        component.execution.python.attr
    ]()
    handler = Mock()
    handler.call_action = AsyncMock(
        return_value={
            "message": {"role": "assistant", "content": "Model answer"},
            "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11},
        }
    )
    runner.bind_runtime(plugin_runtime_handler=handler)
    ctx = RunnerContext.model_validate(
        {
            "run_id": "demo",
            "trigger": {"type": "message.received"},
            "event": {
                "event_id": "event",
                "event_type": "message.received",
                "source": "test",
            },
            "input": {"text": "Welcome"},
            "delivery": {"surface": "pipeline"},
            "config": {"model": "primary"},
            "resources": {
                "models": [{"model_id": "primary", "operations": ["invoke"]}]
            },
            "runtime": {},
        }
    )
    return component, runner, handler, ctx


def test_generate_runner_declares_usage_and_builds(tmp_path, generated_runner):
    from langbot_plugin.cli.commands.buildplugin import build_plugin_process

    component, *_ = generated_runner
    assert (
        tmp_path / "requirements.txt"
    ).read_text().strip() == "langbot-plugin>=0.7.37,<0.8"
    assert component.spec["usages"] == ["agent"]
    assert component.spec["permissions"] == {"models": ["invoke"]}
    assert component.spec["capabilities"] == {}
    [selector] = component.spec["config"]
    assert selector["name"] == "model" and selector["type"] == "llm-model-selector"
    assert selector["required"] is True
    assert (
        "permissions"
        not in yaml.safe_load((tmp_path / "manifest.yaml").read_text())["spec"]
    )
    assert build_plugin_process(str(tmp_path / "dist"))


@pytest.mark.asyncio
@pytest.mark.parametrize("turn", ["chat", "reference", "schedule", "denied", "empty"])
async def test_generated_runner_delivers_only_current_turn(generated_runner, turn):
    from langbot_plugin.api.entities.builtin.runner import ActorContext
    from langbot_plugin.api.entities.builtin.runner.turn_input import ScheduledTurn
    from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

    _, runner, handler, ctx = generated_runner
    ctx.context.query_text = "Lookup only"
    if turn != "chat":
        ctx.context.turn_references = ["Reference marker"]
    if turn in ("schedule", "denied"):
        ctx.trigger.type = ctx.event.event_type = "schedule.triggered"
        ctx.trigger.source = ctx.event.source = "scheduler"
        ctx.actor = ActorContext(actor_type="system", actor_id="scheduler")
        ctx.event.event_id = "schedule:demo"
        ctx.event.data = {
            "schedule": {"run_uuid": "demo"},
            "instruction_author": "member",
            "instruction": "Raw event instruction",
        }
        ctx.input.text = ""
        ctx.context.scheduled_task = ScheduledTurn(
            instruction_author="agent",
            instruction="Prepare the checklist",
            task_mode="internal",
        )
        if turn == "denied":
            ctx.context.scheduled_task = None
            ctx.input.text = "MCP context only"
    elif turn == "empty":
        ctx.input.text = ""

    [event] = [result async for result in runner.invoke(ctx)]
    if turn in ("denied", "empty"):
        expected = (
            "runner.invalid_schedule" if turn == "denied" else "runner.empty_input"
        )
        assert event.type == "run.failed" and event.data["code"] == expected
        handler.call_action.assert_not_awaited()
        return
    assert event.type == "run.completed"
    assert event.data["message"]["content"] == "Model answer"
    assert event.usage.total_tokens == 11
    handler.call_action.assert_awaited_once()
    action, payload, _ = handler.call_action.await_args.args
    assert action == PluginToRuntimeAction.INVOKE_LLM
    assert payload["run_id"] == "demo" and payload["llm_model_uuid"] == "primary"
    [message] = payload["messages"]
    text = message["content"]
    assert message["role"] == "user" and text == ctx.get_turn_input()
    assert text.count("Reference marker") == int(turn != "chat")
    assert "Lookup only" not in text and "Raw event instruction" not in text
    if turn == "schedule":
        assert text.count("Prepare the checklist") == 1 and ctx.input.to_text() == ""
    else:
        assert text.endswith("Welcome")


@pytest.mark.asyncio
async def test_generated_runner_leaves_controls_out_of_model_input(
    generated_runner, monkeypatch
):
    from langbot_plugin.api.entities.builtin.runner import SessionReply, SessionRequest

    _, runner, handler, ctx = generated_runner
    ctx.session_control = SessionRequest(operation="current")
    ctx.context.turn_references = ["Reference marker"]
    monkeypatch.setattr(
        type(ctx), "get_turn_input", lambda _: pytest.fail("rendered control")
    )
    runner.manage_session = AsyncMock(return_value=SessionReply(text="Control result"))
    [event] = [result async for result in runner.invoke(ctx)]
    assert event.data["session_control"]["text"] == "Control result"
    handler.call_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_generated_runner_requires_selected_authorized_model(generated_runner):
    from langbot_plugin.api.proxies.runner import PermissionDeniedError

    _, runner, handler, ctx = generated_runner
    ctx.config.clear()
    [event] = [item async for item in runner.invoke(ctx)]
    assert event.type == "run.failed" and event.data["code"] == "runner.no_model"
    ctx.config["model"] = "unbound"
    with pytest.raises(PermissionDeniedError):
        _ = [item async for item in runner.invoke(ctx)]
    handler.call_action.assert_not_awaited()
