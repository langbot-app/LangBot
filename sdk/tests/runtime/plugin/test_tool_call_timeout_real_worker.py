"""Host-requested tool call timeouts through a real plugin subprocess."""

import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest
import yaml

from langbot_plugin.entities.io.actions.enums import (
    LangBotToRuntimeAction,
    RuntimeToPluginAction,
)
from langbot_plugin.runtime.context import RuntimeContext
from langbot_plugin.runtime.io.connections.stdio import StdioConnection
from langbot_plugin.runtime.io.handlers import plugin as plugin_handler_module
from langbot_plugin.runtime.io.handlers.control import ControlConnectionHandler
from langbot_plugin.runtime.io.handlers.plugin import PluginConnectionHandler
from langbot_plugin.runtime.plugin.container import (
    PluginContainer,
    RuntimeContainerStatus,
)
from langbot_plugin.runtime.plugin.mgr import PluginManager
from tests.helpers.protocol import ProtocolConnection, ProtocolSession
from tests.runtime.io.handlers.test_control_handler import (
    TEST_INSTALLATION_BINDING,
    TEST_RUNTIME_CONFIG,
)


SLEEP_TOOL = """import asyncio
from langbot_plugin.api.definition.components.tool.tool import Tool
class Probe(Tool):
    async def call(self, params):
        try:
            await asyncio.sleep(float(params["seconds"]))
        except asyncio.CancelledError:
            with open("cancelled.txt", "a", encoding="utf-8") as marker:
                marker.write(str(params["seconds"]) + "\\n")
            raise
        return "slept " + str(params["seconds"])
"""


def _write_sleep_plugin(root):
    root.mkdir()
    (root / "components").mkdir()
    manifest = {
        "apiVersion": "v1",
        "kind": "Plugin",
        "metadata": {
            "author": "tester",
            "name": "sleeper",
            "version": "1.0.0",
            "label": {"en_US": "sleeper"},
        },
        "spec": {"components": {"Tool": {"fromFiles": ["components/probe.yaml"]}}},
        "execution": {"python": {"path": "main.py", "attr": "Probe"}},
    }
    (root / "manifest.yaml").write_text(yaml.safe_dump(manifest))
    (root / "main.py").write_text(
        "from langbot_plugin.api.definition.plugin import BasePlugin\n"
        "class Probe(BasePlugin):\n    pass\n"
    )
    component = {
        "apiVersion": "v1",
        "kind": "Tool",
        "metadata": {"name": "sleep", "label": {"en_US": "Sleep"}},
        "spec": {},
        "execution": {"python": {"path": "probe.py", "attr": "Probe"}},
    }
    (root / "components/probe.yaml").write_text(yaml.safe_dump(component))
    (root / "components/probe.py").write_text(SLEEP_TOOL)


@pytest.mark.asyncio
async def test_call_tool_timeout_seconds_governs_real_plugin_call(
    tmp_path, monkeypatch
):
    # Shrink the Runtime's built-in default so the test proves that a
    # host-supplied ``timeout_seconds`` both lowers and raises the limit.
    monkeypatch.setattr(plugin_handler_module, "LONG_RUNNING_OPERATION_TIMEOUT", 1.0)

    context = RuntimeContext()
    context.ws_debug_port = 0
    manager = PluginManager(context)
    manager.worker_launcher.nsjail_path = None
    context.plugin_mgr = manager
    manager.plugins = []

    root = tmp_path / "sleeper"
    _write_sleep_plugin(root)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "langbot_plugin.cli.__init__",
        "run",
        "-s",
        "--prod",
        cwd=root,
        env=dict(
            os.environ,
            LANGBOT_PLUGIN_REGISTRATION_CAPABILITY="e2e-only-capability",
            LANGBOT_PLUGIN_FILE_STORAGE_DIR=str(root / "transfer"),
            PYTHONUNBUFFERED="1",
        ),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    handler = None
    task = None
    session = None
    try:
        wire = StdioConnection(process.stdout, process.stdin, process)
        registration = json.loads(await asyncio.wait_for(wire.receive(), 20))
        assert registration["action"] == "register_plugin"
        plugin = PluginContainer.from_dict(registration["data"]["plugin_container"])
        await wire.send(
            json.dumps(
                {
                    "seq_id": registration["seq_id"],
                    "code": 0,
                    "message": "ok",
                    "data": {},
                }
            )
        )
        handler = PluginConnectionHandler(
            wire, context, process, file_storage_dir=str(root / "host-transfer")
        )
        task = asyncio.create_task(handler.run())
        await handler.call_action(
            RuntimeToPluginAction.INITIALIZE_PLUGIN,
            {"plugin_settings": {"enabled": True, "priority": 1, "plugin_config": {}}},
        )
        plugin.enabled = True
        plugin.status = RuntimeContainerStatus.INITIALIZED
        plugin._runtime_plugin_handler = handler
        manager.plugins.append(plugin)

        control = ControlConnectionHandler(ProtocolConnection(), context)
        context.activate_control_handler(control)
        control.configure_runtime(TEST_RUNTIME_CONFIG)
        binding = TEST_INSTALLATION_BINDING.model_copy(
            update={"installation_uuid": "installation-sleeper"}
        )
        context.activate_installation_binding(binding)
        manager._installations[binding] = SimpleNamespace(plugin_container=plugin)
        session = ProtocolSession(control, default_action_context=binding)
        await session.__aenter__()

        async def call(seconds, seq_id, **extra):
            # ProtocolSession.request only waits 0.5s; tools here sleep longer.
            start = len(control.conn.sent)
            await control.conn.send_peer_request(
                LangBotToRuntimeAction.CALL_TOOL.value,
                {
                    "tool_name": "sleep",
                    "tool_parameters": {"seconds": seconds},
                    "session": {},
                    "query_id": 1,
                    **extra,
                },
                seq_id,
                binding,
            )
            for _ in range(1000):
                if len(control.conn.sent) > start:
                    return json.loads(control.conn.sent[-1])
                await asyncio.sleep(0.01)
            raise AssertionError("no call_tool response within 10s")

        # Legacy Core payload (no timeout_seconds): Runtime default applies.
        legacy = await call(1.5, 1)
        assert legacy["code"] != 0
        assert "timed out" in legacy["message"].lower()

        # A larger configured timeout lets the same long tool finish.
        raised = await call(1.5, 2, timeout_seconds=5)
        assert raised["code"] == 0, raised
        assert raised["data"] == {"tool_response": "slept 1.5"}

        # A smaller configured timeout cuts a tool short of the default.
        lowered = await call(0.8, 3, timeout_seconds=0.3)
        assert lowered["code"] != 0
        assert "timed out" in lowered["message"].lower()

        # Invalid values fall back to the Runtime default instead of failing.
        fallback = await call(0.2, 4, timeout_seconds="soon")
        assert fallback["code"] == 0, fallback
        assert (root / "cancelled.txt").read_text().splitlines() == ["1.5", "0.8"]
    finally:
        if session is not None:
            await session.__aexit__(None, None, None)
        if handler is not None:
            await handler.close()
        if process.returncode is None:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except TimeoutError:
                process.kill()
                await process.wait()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
