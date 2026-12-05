"""LANG-877: a real dedicated worker reads its config in initialize() and its
background tasks keep calling Host APIs after initialize() returns."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import zipfile

import pytest

from langbot_plugin.entities.io.actions.enums import RuntimeToPluginAction
from langbot_plugin.entities.io.context import InstallationBinding, PluginWorkerPolicy
from langbot_plugin.runtime.context import RuntimeContext
from langbot_plugin.runtime.io.handlers.plugin import PluginConnectionHandler
from langbot_plugin.runtime.plugin.artifact import PluginArtifactStore
from langbot_plugin.runtime.plugin.dependency_environment import (
    PluginDependencyEnvironment,
)
from langbot_plugin.runtime.plugin.worker_launcher import (
    PluginWorkerLauncher,
    PluginWorkerLaunchSpec,
)

MANIFEST = """
apiVersion: v1
kind: Plugin
metadata:
  author: tester
  name: pollerdemo
  version: 1.0.0
  label:
    en_US: PollerDemo
spec:
  components: {}
execution:
  python:
    path: main.py
    attr: PollerDemo
"""

MAIN = """
import asyncio
import logging
from langbot_plugin.api.definition.plugin import BasePlugin

logger = logging.getLogger(__name__)


class PollerDemo(BasePlugin):
    async def initialize(self):
        logger.warning("init-config=%s", sorted(self.get_config().items()))
        self._task = asyncio.create_task(self._loop())

    async def _loop(self):
        await asyncio.sleep(0.3)
        logger.warning("bg-config=%s", sorted(self.get_config().items()))
        try:
            bots = await self.get_bots()
            logger.warning("bg-call=ok %s", bots)
        except Exception as exc:
            logger.warning("bg-call=%s: %s", type(exc).__name__, exc)
"""


def _binding_and_spec(tmp_path):
    package_io = io.BytesIO()
    with zipfile.ZipFile(package_io, "w") as archive:
        archive.writestr("manifest.yaml", MANIFEST)
        archive.writestr("main.py", MAIN)
    package = package_io.getvalue()
    digest = hashlib.sha256(package).hexdigest()
    binding = InstallationBinding(
        instance_uuid="instance-1",
        workspace_uuid="workspace-a",
        placement_generation=1,
        installation_uuid="installation-a",
        runtime_revision=1,
        artifact_digest=digest,
    )
    store = PluginArtifactStore(tmp_path / "plugin-runtime")
    artifact = store.install_package(package, digest)
    dependency_root = tmp_path / "plugin-runtime" / "environment"
    dependency_path = dependency_root / "site-packages"
    dependency_path.mkdir(parents=True)
    spec = PluginWorkerLaunchSpec(
        binding=binding,
        artifact=artifact,
        paths=store.ensure_installation_paths(binding),
        registration_capability="e2e-only-capability",
        runtime_ws_url="ws://localhost:5401/plugin/ws",
        dependency_environment=PluginDependencyEnvironment(
            digest="b" * 64,
            artifact_digest=digest,
            requirements_digest="c" * 64,
            runtime_fingerprint="d" * 64,
            root_path=dependency_root,
            site_packages_path=dependency_path,
        ),
    )
    return binding, spec


@pytest.mark.asyncio
async def test_dedicated_worker_initialize_config_and_background_host_call(tmp_path):
    launcher = PluginWorkerLauncher(
        nsjail_path="", cgroup_v2_available=False, platform="linux"
    )
    launcher.configure(
        PluginWorkerPolicy(
            max_cpus=1,
            max_memory_mb=512,
            max_pids=64,
            max_open_files=256,
            max_file_size_mb=16,
            require_hard_limits=False,
        ),
        "oss_dev",
    )
    binding, spec = _binding_and_spec(tmp_path)
    controller = launcher.create_controller(spec)
    context = RuntimeContext()
    captured: dict[str, list] = {}
    host_calls: list[str] = []

    async def on_connection(connection):
        registration = json.loads(await asyncio.wait_for(connection.receive(), 30))
        assert registration["action"] == "register_plugin"
        await connection.send(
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
            connection,
            context,
            stdio_process=controller.process,
            file_storage_dir=str(tmp_path / "host-transfer"),
            log_plugin="tester/pollerdemo",
        )

        async def get_bots(data):
            host_calls.append("get_bots")
            from langbot_plugin.entities.io.resp import ActionResponse

            return ActionResponse.success({"bots": ["bot-1"]})

        handler.actions["get_bots"] = get_bots
        task = asyncio.create_task(handler.run())
        try:
            await handler.call_action(
                RuntimeToPluginAction.INITIALIZE_PLUGIN,
                {
                    "plugin_settings": {
                        "enabled": True,
                        "priority": 1,
                        "plugin_config": {"group_ids": "G", "token": "t"},
                    }
                },
                action_context=binding,
            )
            for _ in range(200):
                logs = handler.log_buffer.get_logs()
                if any("bg-call=" in e["text"] for e in logs):
                    break
                await asyncio.sleep(0.05)
            captured["logs"] = handler.log_buffer.get_logs()
        finally:
            handler.log_buffer.stop_reader()
            task.cancel()

    await asyncio.wait_for(controller.run(on_connection), 60)

    text = "\n".join(entry["text"] for entry in captured["logs"])
    expected = "[('group_ids', 'G'), ('token', 't')]"
    assert f"init-config={expected}" in text, text
    assert f"bg-config={expected}" in text, text
    assert "bg-call=ok" in text, text
    assert host_calls == ["get_bots"]
