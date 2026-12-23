"""Provider selection, durable identities and runtime dispatch across storage types."""

import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from langbot_plugin.box import workspace_storage as storage
from langbot_plugin.box.actions import LangBotToBoxAction
from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.errors import BoxRuntimeCompatibilityError, BoxValidationError
from langbot_plugin.box.juicefs_workspace import durable_owner as original_owner
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.server import BoxServerHandler
from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV
from tests.helpers.protocol import ProtocolConnection

from .test_durable_workspace import context, spec, stop
from .test_runtime import FakeBackend

LOG = logging.getLogger(__name__)


def test_durable_owner_keeps_existing_directories_across_placements():
    expected = "62c2bb8e78c179ad3b93e75113c1499191847f1b"
    assert original_owner(context(), "assistant") == expected
    assert storage.durable_owner(context(generation=2), "assistant") == expected
    assert storage.durable_owner(context("workspace-b"), "assistant") != expected
    assert storage.durable_owner(context(), "another") != expected


def test_additional_provider_cannot_silently_use_local_handshake(monkeypatch):
    class MissingFeature(storage.LocalWorkspace):
        provider = "missingfeature"

    monkeypatch.setattr(
        storage, "_providers", lambda: (storage.LocalWorkspace, MissingFeature)
    )
    with pytest.raises(ValueError, match="capability"):
        storage.workspace_provider(
            {"workspace_storage": {"provider": "missingfeature"}}
        )


def test_local_description_does_not_provision_a_workspace(tmp_path):
    path = tmp_path / ".langbot-durable-workspaces" / "owner"
    provider = storage.workspace_provider({})
    volume = provider.for_owner(path, 1, locked=True, checkpoints=True)
    assert volume.describe(100) == {}
    assert not path.parent.exists()
    directory, device, inode = volume.acquire(1, 100)
    assert (directory, device, inode) == (
        str(path),
        path.stat().st_dev,
        path.stat().st_ino,
    )
    assert path.with_suffix(".checkpoint-activity").is_file()
    (path / "keep").write_bytes(b"hello")
    volume.close()
    assert volume.describe(100)["size_bytes"] == 5


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="mounted Box storage requires Linux"
)
async def test_another_mount_uses_the_same_runtime_and_handshake(tmp_path, monkeypatch):
    """A test-only mount must not need branches in the RPC or session code."""
    calls = []
    files = tmp_path / "volume"

    class TestMount(storage.MountedWorkspace):
        provider = "example"
        label = "Example"
        feature = "example_workspace"

        @classmethod
        def from_mount(cls, owner, generation):
            assert owner == storage.durable_owner(context(), "assistant")
            volume = cls()
            volume.generation = generation
            return volume

        def describe(self, max_entries):
            return {"exists": files.exists(), "quota_bytes": 4096}

        def acquire(self, quota_mb, max_entries):
            calls.append("acquire")
            files.mkdir()
            return str(files), files.stat().st_dev, files.stat().st_ino

        def usage(self, quota_mb, max_entries):
            calls.append("usage")
            return 312, 3

        def close(self, stopped=True):
            calls.append(("close", stopped))

    monkeypatch.delenv("LANGBOT_BOX_CONFIG", raising=False)
    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / "transfers"))
    monkeypatch.setattr(
        storage, "_providers", lambda: (storage.LocalWorkspace, TestMount)
    )
    backend = FakeBackend(LOG, name="docker")
    rt = BoxRuntime(LOG, backends=[backend], data_dir=tmp_path / "runtime")
    ctx = context()
    handler = BoxServerHandler(
        ProtocolConnection(),
        rt,
        host_control_authenticated=True,
        trusted_instance_uuid=ctx.instance_uuid,
    )
    config = {"backend": "docker", "workspace_storage": {"provider": "example"}}
    client = ActionRPCBoxClient(LOG)

    async def init(action, payload, **kwargs):
        assert action is LangBotToBoxAction.INIT
        response = await handler.actions[action.value](payload)
        return response.data

    client.set_handler(SimpleNamespace(call_action=init))
    try:
        with pytest.raises(ValueError, match="Example"):
            TestMount.validate_runtime(
                {**config, "assistant_workspace_checkpoints": True}
            )
        with pytest.raises(BoxValidationError, match="Example"):
            TestMount.require_backend("host")
        await client.init(config)
        await rt.initialize()
        assert "example_workspace" in (await rt.get_status())["features"]
        assert (await rt.get_durable_workspace("assistant", ctx))["quota_bytes"] == 4096
        assert not files.exists() and not calls
        assert not (
            Path(rt._runtime_workspace_root()) / ".langbot-durable-workspaces"
        ).exists()
        req = spec(ctx)
        with pytest.raises(BoxValidationError, match="checkpoints"):
            await rt.workspace_checkpoint(req, ctx, {})
        await rt.create_session(req, ctx)
        report = await rt.get_storage_analysis(ctx)
        assert report["size_bytes"] == 312
        assert report["directories"][0]["key"] == "example-0"
        await rt.delete_session(req.session_id)
        assert calls[0] == "acquire"
        assert "usage" in calls
        assert calls[-1] == ("close", True)
        assert files.exists()

        async def wrong_provider(*args, **kwargs):
            return dict(
                network_workspace=True,
                directory_archive=True,
                artifact_cache_preflight=True,
                juicefs_workspace=True,
            )

        client.set_handler(SimpleNamespace(call_action=wrong_provider))
        with pytest.raises(BoxRuntimeCompatibilityError, match="Example"):
            await client.init(config)
    finally:
        await handler.close()
        await stop(rt)
