"""OpenSandbox remote lifecycle tests. No Docker daemon or provider credentials needed."""

import json
from types import SimpleNamespace as Item
from unittest.mock import AsyncMock

import pytest
from opensandbox.exceptions.sandbox import SandboxApiException

from langbot_plugin.box import opensandbox_snapshot
from langbot_plugin.box.errors import BoxSessionConflictError
from langbot_plugin.box.opensandbox_snapshot import SnapshotStore


def receipt(tmp_path, generation=1):
    return SnapshotStore(tmp_path / ("a" * 40 + ".opensandbox"), generation)


async def open_session(store, manager, *, network="on", attached=(), cpu=1):
    return await store.prepare(
        manager, "profile", network, 600, attached=attached, resources=[cpu, 512]
    )


@pytest.fixture
async def active(tmp_path):
    store = receipt(tmp_path)
    manager = AsyncMock()
    assert await open_session(store, manager) == (None, None)
    info = Item(
        id="first",
        status=Item(state="Running"),
        metadata={
            "langbot-claim": store.record["claim"],
            "langbot-attempt": store.record["creating"],
        },
    )
    manager.get_sandbox_info.return_value = info
    await store.confirm(Item(id=info.id, get_info=manager.get_sandbox_info))
    snapshots = {}

    async def create(source, *, name):
        snap = Item(
            id="s" + str(len(snapshots)),
            status=Item(state="Ready"),
            name=name,
            sandbox_id=source,
        )
        snapshots[snap.id] = snap
        return snap

    manager.create_snapshot.side_effect = create
    manager.get_snapshot.side_effect = snapshots.__getitem__
    return store, manager, info


async def test_running_owner_is_reconciled_after_runtime_loss(active, tmp_path):
    store, manager, info = active
    with pytest.raises(BoxSessionConflictError, match="active writer"):
        await open_session(receipt(tmp_path), manager, attached={info.id})
    manager.kill_sandbox.assert_not_called()
    successor = receipt(tmp_path, 2)
    assert await open_session(successor, manager) == (None, "s0")
    manager.pause_sandbox.assert_awaited_once_with(info.id)
    manager.kill_sandbox.assert_awaited_once_with(info.id)
    with pytest.raises(BoxSessionConflictError):
        await store.delete(manager, "profile")


@pytest.mark.parametrize("warm", [0, 60])
async def test_removal_guard_only_covers_kill_after_checkpoint(active, warm):
    store, manager, info = active
    guard = AsyncMock()

    async def kill(sandbox_id):
        assert sandbox_id == info.id and store.record["saved"]
        guard.__aenter__.assert_awaited_once()
        guard.__aexit__.assert_not_called()

    manager.kill_sandbox.side_effect = kill
    await store.finish(manager, info.id, warm, removal=guard)
    if warm:
        manager.kill_sandbox.assert_not_called()
        guard.__aenter__.assert_not_called()
    else:
        manager.kill_sandbox.assert_awaited_once()
        guard.__aexit__.assert_awaited_once()


async def test_cold_restore_requires_matching_owner_network_and_service(
    active, tmp_path
):
    store, manager, info = active
    await store.finish(manager, info.id, 0)
    with pytest.raises(BoxSessionConflictError):
        await open_session(receipt(tmp_path), manager, network="off")
    with pytest.raises(BoxSessionConflictError):
        await store.delete(manager, "other")
    ref = store.record["current"]
    (await manager.get_snapshot(ref["id"])).sandbox_id = "foreign"
    with pytest.raises(BoxSessionConflictError):
        await open_session(receipt(tmp_path), manager)
    with pytest.raises(BoxSessionConflictError):
        await store.delete(manager, "profile")
    manager.delete_snapshot.assert_not_called()


async def test_warm_resume_keeps_id_and_never_reuses_an_old_snapshot_name(
    active, tmp_path
):
    store, manager, info = active
    await store.finish(manager, info.id, 120)
    manager.kill_sandbox.assert_not_called()
    info.status.state = "Paused"
    store = receipt(tmp_path)
    assert await open_session(store, manager) == (info.id, None)
    store.update = AsyncMock(wraps=store.update)
    await store.confirm(Item(id=info.id, get_info=manager.get_sandbox_info))
    store.update.assert_not_awaited()
    assert not store.load()["saved"]
    await store.finish(manager, info.id, 0)
    names = [call.kwargs["name"] for call in manager.create_snapshot.await_args_list]
    assert len(set(names)) == 2
    manager.delete_snapshot.assert_awaited_once_with("s0")
    assert store.record["current"]["id"] == "s1"
    await store.delete(manager, "profile")
    assert manager.delete_snapshot.await_count == 2
    assert not store.path.exists()


async def test_changed_resource_limits_force_cold_restore(active, tmp_path):
    store, manager, info = active
    await store.finish(manager, info.id, 120)
    info.status.state = "Paused"
    assert await open_session(receipt(tmp_path), manager, cpu=0.5) == (None, "s0")
    manager.kill_sandbox.assert_awaited_once_with(info.id)


async def test_expired_warm_sandbox_recovers_only_verified_checkpoint(active, tmp_path):
    store, manager, info = active
    await store.finish(manager, info.id, 120)
    manager.get_sandbox_info.reset_mock()
    manager.get_sandbox_info.side_effect = SandboxApiException(status_code=404)
    assert await open_session(receipt(tmp_path), manager) == (None, "s0")
    manager.get_sandbox_info.assert_awaited_once_with(info.id)


async def test_warm_expiry_during_renewal_restores_verified_checkpoint(
    active, tmp_path
):
    store, manager, info = active
    await store.finish(manager, info.id, 120)
    info.status.state = "Paused"
    manager.renew_sandbox.side_effect = SandboxApiException(status_code=404)
    manager.get_sandbox_info.side_effect = [info, SandboxApiException(status_code=404)]
    assert await open_session(receipt(tmp_path), manager) == (None, "s0")
    manager.get_snapshot.assert_awaited_once_with("s0")
    manager.kill_sandbox.assert_not_called()
    manager.create_snapshot.assert_awaited_once()


async def test_ambiguous_renewal_does_not_replace_paused_writer(active, tmp_path):
    store, manager, info = active
    await store.finish(manager, info.id, 120)
    info.status.state = "Paused"
    before = store.load()
    manager.renew_sandbox.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await open_session(receipt(tmp_path), manager)
    assert before == store.load()
    manager.kill_sandbox.assert_not_called()


async def test_poll_backs_off_and_does_not_release_before_ready(active, monkeypatch):
    store, manager, info = active
    create = manager.create_snapshot.side_effect
    now = 0.0
    delays = []

    async def pending(source, *, name):
        snap = await create(source, name=name)
        snap.status.state = "Creating"
        return snap

    async def sleep(seconds):
        nonlocal now
        delays.append(seconds)
        now += seconds
        manager.kill_sandbox.assert_not_called()
        assert store.record["saving"] and not store.record["saved"]

    get = manager.get_snapshot.side_effect

    def poll(sid):
        snap = get(sid)
        if now >= 4:
            snap.status.state = "Ready"
        return snap

    manager.create_snapshot.side_effect = pending
    manager.get_snapshot.side_effect = poll
    monkeypatch.setattr(opensandbox_snapshot, "time", Item(monotonic=lambda: now))
    monkeypatch.setattr(opensandbox_snapshot, "asyncio", Item(sleep=sleep))
    await store.finish(manager, info.id, 0)
    assert delays[0] < 0.25 and delays[-1] > 0.25
    assert len(delays) <= 16
    assert store.load()["current"]["id"] == "s0"
    manager.kill_sandbox.assert_awaited_once_with(info.id)


async def test_cleanup_failure_after_kill_reconciles_from_the_new_checkpoint(
    active, tmp_path
):
    store, manager, info = active
    await store.finish(manager, info.id, 0)
    writer = receipt(tmp_path)
    assert await open_session(writer, manager) == (None, "s0")
    info.id = "second"
    info.metadata["langbot-attempt"] = writer.record["creating"]
    await writer.confirm(Item(id=info.id, get_info=manager.get_sandbox_info))
    manager.delete_snapshot.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await writer.finish(manager, info.id, 0)
    record = writer.load()
    assert record["saved"] and record["current"]["id"] == "s1"
    assert record["base"]["id"] == "s0"
    manager.get_sandbox_info.side_effect = SandboxApiException(status_code=404)
    manager.delete_snapshot.side_effect = SandboxApiException(status_code=404)
    recovered = receipt(tmp_path)
    assert await open_session(recovered, manager) == (None, "s1")
    assert recovered.record["base"]["id"] == "s1"
    assert manager.create_snapshot.await_count == 2
    assert manager.kill_sandbox.await_count == 2


async def test_uncheckpointed_disappearance_or_foreign_metadata_never_replays(
    active, tmp_path
):
    store, manager, info = active
    info.metadata["langbot-claim"] = "other"
    with pytest.raises(BoxSessionConflictError):
        await store.finish(manager, info.id, 0)
    manager.get_sandbox_info.side_effect = SandboxApiException(status_code=404)
    with pytest.raises(BoxSessionConflictError, match="refusing to roll back"):
        await open_session(receipt(tmp_path), manager)
    manager.kill_sandbox.assert_not_called()
    manager.create_snapshot.assert_not_called()


async def test_lost_snapshot_reply_is_recovered_exactly_once(active, tmp_path):
    store, manager, info = active
    create = manager.create_snapshot.side_effect

    async def lose(source, *, name):
        manager.list_snapshots.return_value = Item(
            snapshot_infos=[await create(source, name=name)]
        )
        raise TimeoutError

    manager.create_snapshot.side_effect = lose
    with pytest.raises(TimeoutError):
        await store.finish(manager, info.id, 0)
    manager.kill_sandbox.assert_not_called()
    info.status.state = "Paused"
    assert await open_session(receipt(tmp_path), manager) == (None, "s0")
    manager.create_snapshot.assert_awaited_once()


async def test_uncertain_create_is_not_replayed(tmp_path):
    manager = AsyncMock()
    store = receipt(tmp_path)
    await open_session(store, manager)
    manager.list_sandbox_infos.return_value = Item(sandbox_infos=[])
    with pytest.raises(BoxSessionConflictError):
        await open_session(receipt(tmp_path), manager)
    assert json.loads(store.path.read_text())["creating"] == store.record["creating"]


async def test_without_docker_and_without_crossing_storage_modes(tmp_path, monkeypatch):
    from langbot_plugin.box.opensandbox_workspace import OpenSandboxWorkspace

    monkeypatch.setenv("LANGBOT_OPENSANDBOX_STORAGE", "snapshot")
    monkeypatch.delenv("LANGBOT_OPENSANDBOX_DOCKER_VOLUMES", raising=False)
    monkeypatch.setenv("PATH", "")
    OpenSandboxWorkspace.validate_runtime({"backend": "opensandbox"})
    volume = OpenSandboxWorkspace(tmp_path / ("f" * 40), 1)
    assert volume.snapshots is not None
    volume.receipt.write_text('{"phase":"ready","nonce":"unrelated"}')
    with pytest.raises(BoxSessionConflictError):
        volume.describe(10)


async def test_restored_image_retained_until_its_paused_container_is_gone(
    active, tmp_path
):
    store, manager, info = active
    await store.finish(manager, info.id, 0)
    current = receipt(tmp_path)
    assert await open_session(current, manager) == (None, "s0")
    info.id = "restored"
    info.metadata["langbot-attempt"] = current.record["creating"]
    await current.confirm(Item(id=info.id, get_info=manager.get_sandbox_info))
    await current.finish(manager, info.id, 60)
    assert current.record["base"]["id"] == "s0"
    manager.delete_snapshot.assert_not_called()
    info.status.state = "Paused"
    assert await open_session(current, manager) == ("restored", None)
    await current.finish(manager, info.id, 0)
    assert current.record["current"]["id"] == "s2"
    assert {call.args[0] for call in manager.delete_snapshot.await_args_list} == {
        "s0",
        "s1",
    }
