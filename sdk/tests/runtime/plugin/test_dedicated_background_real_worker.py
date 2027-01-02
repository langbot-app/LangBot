"""LANG-877: a real dedicated worker reads its config in initialize() and its
background tasks keep calling Host APIs after initialize() returns."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import zipfile
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.entities.io.actions.enums import RuntimeToPluginAction
from langbot_plugin.entities.io.context import (
    InstallationBinding,
    PluginWorkerPolicy,
    RuntimeIdentity,
)
from langbot_plugin.runtime.context import RuntimeContext
from langbot_plugin.runtime.io.handlers.plugin import PluginConnectionHandler
from langbot_plugin.runtime.plugin import worker_launcher
from langbot_plugin.runtime.plugin.artifact import PluginArtifactStore
from langbot_plugin.runtime.plugin.dependency_environment import (
    PluginDependencyEnvironment,
    PluginDependencyEnvironmentStore,
)
from langbot_plugin.runtime.plugin.mgr import PluginManager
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


def _launcher():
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
    return launcher


@pytest.mark.asyncio
async def test_dedicated_worker_ready_event_publishes_running_state_atomically(
    tmp_path, monkeypatch
):
    """Waiters on ready_event must observe state='running' immediately without
    racing against the supervisor task waking up from asyncio.wait."""
    binding, _ = _binding_and_spec(tmp_path)
    launcher = _launcher()
    context = RuntimeContext()
    context.bind_runtime(
        RuntimeIdentity(instance_uuid=binding.instance_uuid, runtime_id="test"),
        launcher.policy,
    )
    context.control_handler = AsyncMock()
    context.control_handler.call_action.return_value = dict(
        enabled=True, priority=1, plugin_config={}
    )
    manager = context.plugin_mgr = PluginManager(context)
    manager.worker_launcher = launcher
    manager.artifact_store = PluginArtifactStore(tmp_path / "plugin-runtime")

    observed_states: list[str] = []
    ready_seen = asyncio.Event()

    async def watch_ready(runtime):
        await runtime.ready_event.wait()
        # No extra yield: inspect state on the exact first wakeup after ready_event.set().
        observed_states.append(runtime.state)
        ready_seen.set()

    watcher = None
    try:
        await manager.apply_plugin_installation(binding)
        runtime = manager.installation_runtimes[binding]
        watcher = asyncio.create_task(watch_ready(runtime))
        await asyncio.wait_for(ready_seen.wait(), 15)
        assert observed_states == ["running"]
        assert runtime.error_code is None
        assert runtime.error_message is None
        result = await manager.apply_plugin_installation(binding)
        assert result["state"] == "running"
    finally:
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await manager.shutdown_all_plugins()


@pytest.mark.asyncio
async def test_offline_replay_preserves_running_worker_across_host_updates(
    tmp_path, monkeypatch
):
    binding, _ = _binding_and_spec(tmp_path)
    launcher = _launcher()
    context = RuntimeContext()
    context.bind_runtime(
        RuntimeIdentity(instance_uuid=binding.instance_uuid, runtime_id="test"),
        launcher.policy,
    )
    context.control_handler = AsyncMock()
    context.control_handler.call_action.return_value = dict(
        enabled=True, priority=1, plugin_config={}
    )
    manager = context.plugin_mgr = PluginManager(context)
    manager.worker_launcher = launcher
    manager.artifact_store = PluginArtifactStore(tmp_path / "plugin-runtime")
    monkeypatch.setenv("LANGBOT_PLUGIN_PYPI_INDEX_URL", "https://mirror.invalid/simple")
    try:
        await manager.apply_plugin_installation(binding)
        runtime = manager.installation_runtimes[binding]
        await asyncio.wait_for(runtime.ready_event.wait(), 15)
        process = runtime.plugin_handler.stdio_process
        original = runtime.dependency_environment
        offline = AsyncMock(side_effect=AssertionError("unexpected reinstall"))
        monkeypatch.setattr(launcher, "_install_dependency_environment_direct", offline)
        markers = worker_launcher.default_environment()
        for change in (
            "platform_release",
            "platform_version",
            "python_full_version",
            "index",
            "pip",
        ):
            with monkeypatch.context() as patch:
                if change == "index":
                    patch.setenv(
                        "LANGBOT_PLUGIN_PYPI_INDEX_URL",
                        "https://mirror.invalid/simple/",
                    )
                elif change == "pip":
                    patch.setattr(
                        launcher, "_direct_installer_identity", lambda: ("pip", "99.0")
                    )
                else:
                    patch.setattr(
                        worker_launcher,
                        "default_environment",
                        lambda: {**markers, change: "updated"},
                    )
                manager.dependency_environment_store = PluginDependencyEnvironmentStore(
                    manager.artifact_store.base_path
                )
                result = await manager.apply_plugin_installation(binding)
                offline.assert_not_awaited()
                assert result["state"] == "running", change
                assert runtime.dependency_environment == original
                assert runtime.plugin_handler.stdio_process is process
                assert process.returncode is None
    finally:
        await manager.shutdown_all_plugins()


@pytest.mark.asyncio
async def test_replace_worker_while_registration_is_pending(tmp_path, monkeypatch):
    """Roll back a revision between opening its stdio transport and registration."""
    binding, spec = _binding_and_spec(tmp_path)
    context = RuntimeContext()
    launcher = _launcher()
    context.bind_runtime(
        RuntimeIdentity(instance_uuid=binding.instance_uuid, runtime_id="test"),
        launcher.policy,
    )
    manager = PluginManager(context)
    context.plugin_mgr = manager
    manager.worker_launcher = launcher
    manager.artifact_store = PluginArtifactStore(tmp_path / "plugin-runtime")
    monkeypatch.setattr(
        launcher,
        "prepare_dependency_environment",
        AsyncMock(return_value=spec.dependency_environment),
    )
    connected = asyncio.get_running_loop().create_future()
    add = manager.add_plugin_handler

    async def record(handler):
        connected.set_result(handler)
        await add(handler)

    monkeypatch.setattr(manager, "add_plugin_handler", record)
    replacement = binding.model_copy(update={"runtime_revision": 2})
    try:
        await manager.apply_plugin_installation(binding)
        worker = await asyncio.wait_for(connected, 10)
        assert manager._pending_registrations
        process = worker.stdio_process
        assert process is not None and process.returncode is None
        shutdown = AsyncMock(wraps=worker.shutdown_plugin)
        monkeypatch.setattr(worker, "shutdown_plugin", shutdown)
        await manager.apply_plugin_installation(replacement, enabled=False)
        assert context.is_current_installation_binding(replacement)
        assert binding not in manager.installation_runtimes
        assert worker not in manager.plugin_handlers
        assert not manager._pending_registrations
        assert process.returncode is not None
        assert not worker.log_buffer.get_logs(level="ERROR")
        shutdown.assert_not_awaited()
    finally:
        await manager.shutdown_all_plugins()


@pytest.mark.asyncio
async def test_dedicated_worker_initialize_config_and_background_host_call(tmp_path):
    launcher = _launcher()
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
