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


@pytest.mark.asyncio
async def test_generate_runner_declares_usage_and_builds(tmp_path, monkeypatch):
    from langbot_plugin.api.entities.builtin.runner import RunnerContext
    from langbot_plugin.api.proxies.runner import PermissionDeniedError
    from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction
    from langbot_plugin.cli.commands.buildplugin import build_plugin_process
    from langbot_plugin.utils.discover.engine import ComponentDiscoveryEngine

    _write_plugin_manifest(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        gencomponent,
        "input_form_values",
        lambda fields: {
            "runner_name": "echo",
            "runner_label": "Echo",
            "runner_description": "Echo input",
            "runner_attr": "EchoRunner",
        },
    )
    gencomponent.generate_component_process("Runner")
    component = ComponentDiscoveryEngine().load_component_manifest(
        "components/runner/echo.yaml"
    )
    assert component is not None
    assert component.spec["usages"] == ["agent"]
    assert component.spec["permissions"] == {"knowledge_bases": ["retrieve"]}
    assert component.spec["capabilities"] == {"knowledge_retrieval": True}
    [selector] = component.spec["config"]
    assert selector["type"] == "knowledge-base-multi-selector"
    assert selector["default"] == []
    assert (
        "permissions"
        not in yaml.safe_load((tmp_path / "manifest.yaml").read_text())["spec"]
    )
    assert build_plugin_process(str(tmp_path / "dist"))

    runner = runpy.run_path("components/runner/echo.py")[
        component.execution.python.attr
    ]()
    handler = Mock()
    handler.call_action = AsyncMock()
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
            "resources": {
                "knowledge_bases": [{"kb_id": "docs", "operations": ["retrieve"]}]
            },
            "runtime": {},
        }
    )

    async def reply():
        [event] = [item async for item in runner.invoke(ctx)]
        assert event.type == "run.completed"
        return event.data["message"]["content"]

    assert await reply() == "Received: Welcome"
    handler.call_action.assert_not_called()
    ctx.config[selector["name"]] = ["docs"]
    handler.call_action.return_value = {
        "results": [
            {
                "content": [
                    {"type": "text", "text": "Welcome aboard!"},
                    {"type": "image_url"},
                ]
            }
        ]
    }
    assert await reply() == "Welcome aboard!"
    assert handler.call_action.await_args.args[:2] == (
        PluginToRuntimeAction.RETRIEVE_KNOWLEDGE_BASE,
        {
            "run_id": "demo",
            "kb_id": "docs",
            "query_text": "Welcome",
            "top_k": 1,
            "filters": {},
        },
    )
    handler.call_action.return_value = {"results": []}
    assert await reply() == "No matching text."
    ctx.config[selector["name"]] = ["unbound"]
    with pytest.raises(PermissionDeniedError):
        await reply()
    assert handler.call_action.await_count == 2
