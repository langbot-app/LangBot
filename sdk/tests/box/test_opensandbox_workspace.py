"""Provider selection, ownership and lifecycle checks without a Docker daemon."""

import json
from unittest.mock import Mock

import pytest

from langbot_plugin.box import opensandbox_workspace as storage
from langbot_plugin.box.errors import (
    BoxError,
    BoxSessionConflictError,
    BoxValidationError,
)
from langbot_plugin.box.workspace_storage import LocalWorkspace, workspace_provider

CONFIG = {"backend": "opensandbox", "workspace_storage": {"provider": "opensandbox"}}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    volume = storage.OpenSandboxWorkspace.for_owner(
        tmp_path / ("a" * 40), 2, locked=True, checkpoints=False
    )
    volumes = {}
    attached = []

    def docker(*args):
        if args[0] == "ps":
            assert args[3] == "volume=" + volume.name
            return "\n".join(attached)
        assert args[0] == "volume"
        if args[1] == "ls":
            assert args[-1] == f"name=^{volume.name}$"
            return volume.name if volumes else ""
        if args[1] == "create":
            assert args[-1] == volume.name
            key, nonce = args[-2].split("=")
            volumes[volume.name] = {
                "Name": volume.name,
                "Driver": "local",
                "Labels": {key: nonce},
            }
            return volume.name
        if args[1] == "inspect":
            return json.dumps(volumes[args[2]])
        assert args[1] == "rm" and args[2] == volume.name and not attached
        del volumes[args[2]]
        return volume.name

    monkeypatch.setattr(storage, "_docker", docker)
    return volume, volumes, attached


def test_requires_deployment_opt_in_and_matching_provider(monkeypatch, tmp_path):
    provider = workspace_provider(CONFIG)
    assert provider.features() == ["opensandbox_workspace"]
    monkeypatch.delenv("LANGBOT_OPENSANDBOX_DOCKER_VOLUMES", raising=False)
    with pytest.raises(ValueError, match="LANGBOT_OPENSANDBOX"):
        provider.validate_runtime(CONFIG)
    monkeypatch.setenv("LANGBOT_OPENSANDBOX_DOCKER_VOLUMES", "1")
    monkeypatch.setattr(storage.shutil, "which", Mock(return_value="/bin/docker"))
    provider.validate_runtime(CONFIG)
    for update in (
        {"backend": "docker"},
        {"admission": {"required": True}},
        {"assistant_workspace_checkpoints": True},
    ):
        with pytest.raises(ValueError):
            provider.validate_runtime({**CONFIG, **update})
    with pytest.raises(BoxValidationError):
        provider.require_backend("docker")
    with pytest.raises(BoxValidationError):
        LocalWorkspace.require_backend("opensandbox")
    with pytest.raises(BoxValidationError):
        provider.for_owner(tmp_path / ("a" * 40), 1, locked=False, checkpoints=False)
    with pytest.raises(BoxValidationError):
        provider(tmp_path / "not-an-owner", 2)


def test_claim_survives_replacement_and_only_its_owner_can_reset(workspace):
    volume, volumes, attached = workspace
    assert not volume.describe(10)["exists"]
    volume.delete()
    volume.acquire(1, 10)
    attached.append("container sandbox1")
    volume.confirm_start("sandbox1")
    assert volume.describe(10)["exists"]
    with pytest.raises(BoxSessionConflictError, match="attached"):
        volume.delete()
    with pytest.raises(BoxSessionConflictError, match="attached"):
        volume.acquire(1, 10)
    attached.clear()
    path = volume.receipt.with_suffix("")
    with pytest.raises(BoxSessionConflictError):
        LocalWorkspace.checked_path(path, create_parent=False)
    restored = storage.OpenSandboxWorkspace(path, 3)
    restored.acquire(1, 10)
    attached.append("container sandbox2")
    restored.confirm_start("sandbox2")
    attached.clear()
    with pytest.raises(BoxSessionConflictError, match="newer placement"):
        volume.delete()
    assert len(volumes) == 1
    restored.delete()
    restored.delete()
    assert not volumes and not restored.receipt.exists()


@pytest.mark.parametrize(
    "change",
    [
        {"Labels": {}},
        {"Options": {"type": "bind"}},
        {"Driver": "other"},
        {"Name": "unrelated"},
    ],
)
def test_no_adoption_or_deletion_of_foreign_volumes(workspace, change):
    volume, volumes, attached = workspace
    volume.acquire(1, 10)
    attached.append("container sandbox")
    volume.confirm_start("sandbox")
    attached.clear()
    volumes[volume.name].update(change)
    with pytest.raises(BoxSessionConflictError, match="ownership"):
        volume.acquire(1, 10)
    with pytest.raises(BoxSessionConflictError, match="ownership"):
        volume.delete()
    assert volume.name in volumes


def test_unknown_start_is_fenced_and_never_treated_as_absent(workspace):
    volume, volumes, attached = workspace
    volume.acquire(1, 10)
    attached.append("container unexpected")
    with pytest.raises(BoxSessionConflictError, match="expected Docker volume"):
        volume.confirm_start("actual")
    attached.clear()
    assert volume.describe(10)["exists"]
    with pytest.raises(BoxSessionConflictError, match="unconfirmed"):
        volume.acquire(1, 10)
    with pytest.raises(BoxSessionConflictError, match="unconfirmed"):
        volume.delete()
    assert volumes


def test_lost_delete_reply_is_reconciled_without_reprovisioning(workspace, monkeypatch):
    volume, volumes, attached = workspace
    volume.acquire(1, 10)
    attached.append("container sandbox")
    volume.confirm_start("sandbox")
    attached.clear()
    docker = storage._docker

    def lost(*args):
        result = docker(*args)
        if args[:2] == ("volume", "rm"):
            raise BoxError("lost response")
        return result

    monkeypatch.setattr(storage, "_docker", lost)
    with pytest.raises(BoxError, match="lost response"):
        volume.delete()
    assert not volumes and volume.describe(10)["exists"]
    with pytest.raises(BoxSessionConflictError):
        volume.acquire(1, 10)
    volume.delete()
    assert not volume.describe(10)["exists"]


def test_confirmed_rejection_allows_retry_but_attached_writer_stays_fenced(workspace):
    volume, volumes, attached = workspace
    volume.acquire(1, 10)
    volume.confirm_rejection()
    volume.acquire(1, 10)
    attached.append("container sandbox")
    volume.confirm_rejection()
    with pytest.raises(BoxSessionConflictError, match="unconfirmed"):
        volume.acquire(1, 10)
    assert volumes


def test_missing_volume_never_silently_replaces_a_kept_project(workspace):
    volume, volumes, attached = workspace
    volume.acquire(1, 10)
    attached.append("container sandbox")
    volume.confirm_start("sandbox")
    attached.clear()
    volumes.clear()
    with pytest.raises(BoxSessionConflictError, match="missing"):
        volume.acquire(1, 10)
    assert not volumes
