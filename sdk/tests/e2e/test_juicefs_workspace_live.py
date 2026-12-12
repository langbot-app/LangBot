"""Real JuiceFS, PostgreSQL and MinIO. Only the sandbox process is a double."""

from contextlib import ExitStack, asynccontextmanager, contextmanager
import errno
import logging
import os
import secrets
from unittest.mock import patch

import pytest

from langbot_plugin.box.errors import BoxSessionConflictError, BoxValidationError
from langbot_plugin.box.runtime import BoxRuntime
from tests.box.test_durable_workspace import context, spec, stop
from tests.box.test_runtime import FakeBackend


_BINARY = os.environ.get("LANGBOT_TEST_JUICEFS")
_LOG = logging.getLogger(__name__)
_FILE = "/workspace/report.bin"
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not _BINARY, reason="requires the disposable JuiceFS CI stack"),
]


@contextmanager
def formatted_volume(work):
    # The SDK also runs standalone. Only this opt-in job needs the repo's CI helpers.
    from scripts.probes.box_lazy_workspace import (
        metadata_store,
        object_store,
        run,
    )

    credentials = dict(
        MINIO_ROOT_USER="probe", MINIO_ROOT_PASSWORD=secrets.token_hex(24)
    )
    with (
        metadata_store(os.environ["POSTGRES_IMAGE"], work) as meta,
        object_store(os.environ["MINIO_IMAGE"], credentials) as bucket,
    ):
        env = {**os.environ, **meta.env}
        run(
            _BINARY,
            "format",
            "--storage",
            "minio",
            "--bucket",
            bucket,
            meta.url,
            "workspace-test",
            env=dict(
                env,
                ACCESS_KEY=credentials["MINIO_ROOT_USER"],
                SECRET_KEY=credentials["MINIO_ROOT_PASSWORD"],
            ),
        )
        yield meta


@pytest.fixture(scope="module")
def volume(tmp_path_factory):
    from scripts.probes.box_lazy_workspace import mounted, run

    work = tmp_path_factory.mktemp("juicefs")
    with formatted_volume(work) as meta:
        env = {**os.environ, **meta.env}
        with mounted(_BINARY, meta, work, "admin") as admin:

            def mount(
                root,
                owner,
                *,
                marker=None,
                capacity="64M",
                inodes=4000,
                default_cache=False,
            ):
                directory = admin / owner
                if not directory.exists():
                    directory.mkdir(mode=0o700)
                    (directory / ".langbot-owner").write_text((marker or owner) + "\n")
                    run(
                        _BINARY,
                        "quota",
                        "set",
                        meta.url,
                        "--path",
                        "/" + owner,
                        "--capacity",
                        capacity,
                        "--inodes",
                        str(inodes),
                        env=env,
                    )
                options = ["--subdir", "/" + owner]
                if not default_cache:
                    options.extend(
                        ["--entry-cache=0s", "--dir-entry-cache=0s", "--attr-cache=0s"]
                    )
                return mounted(_BINARY, meta, root, owner, mount_options=options)

            yield mount


@asynccontextmanager
async def box(root, monkeypatch, volume, contexts, *, missing=False, **options):
    root.mkdir(mode=0o700)
    monkeypatch.setenv("LANGBOT_BOX_JUICEFS_ROOT", str(root))
    monkeypatch.delenv("LANGBOT_BOX_CONFIG", raising=False)
    if volume is not None:
        monkeypatch.delenv("LANGBOT_BOX_JUICEFS_AUTO", raising=False)
    runtime = BoxRuntime(
        _LOG,
        backends=[FakeBackend(_LOG, name="docker")],
        instance_id=contexts[0].instance_uuid,
        data_dir=root.parent / (root.name + "-identity"),
    )
    with ExitStack() as stack:
        # In automatic mode no owner directory or mount exists before first use.
        for ctx in contexts if volume is not None else ():
            owner = runtime._durable_owner(ctx, "assistant")
            if missing:
                # A mount point and valid marker left on local disk are not a volume.
                (root / owner).mkdir()
                (root / owner / ".langbot-owner").write_text(owner)
            else:
                view = stack.enter_context(volume(root, owner, **options))
                assert view.is_mount()
        runtime.init(
            {
                "backend": "docker",
                "workspace_storage": {"provider": "juicefs"},
                "limits": {"max_workspace_entries": 4000},
            }
        )
        try:
            await runtime.initialize()
            yield runtime
        finally:
            await stop(runtime)


def request(ctx):
    return spec(ctx, workspace_quota_mb=64, durable_turn_id=secrets.token_hex(16))


async def test_quota_release_and_fresh_client(tmp_path, monkeypatch, volume):
    ctx = context("remount")
    async with box(tmp_path / "first", monkeypatch, volume, [ctx]) as runtime:
        req = request(ctx)
        info = await runtime.create_session(req, ctx)
        assert info["durable_turn_tracked"]
        generation = info["session_generation"]
        await runtime.upload_file(req.session_id, _FILE, b"preserved", ctx)
        view = tmp_path / "first" / runtime._durable_owner(ctx, "assistant")
        assert (view / "files/report.bin").read_bytes() == b"preserved"
        # Trip on both the normal quota walk and its in-guest fallback.
        with (
            patch("os.scandir", side_effect=AssertionError("full workspace walk")),
            patch.object(
                runtime, "_usage_from_inside", side_effect=AssertionError("guest walk")
            ),
        ):
            bound = spec(
                ctx, workspace_quota_mb=64, expected_session_generation=generation
            )
            assert (await runtime.execute(bound, action_context=ctx)).ok
            kept = await runtime.get_durable_workspace("assistant", ctx)
            assert kept["exists"] and kept["quota_bytes"] == 64 * 1024**2
            usage = await runtime.get_storage_analysis(ctx)
            assert any(
                d["path"] == "/workspace" and d["exists"] for d in usage["directories"]
            )
        assert await runtime.finish_durable_turn(
            req.session_id, generation, req.durable_turn_id
        )
        assert (await runtime.get_capacity(ctx))["used"] == 0
        assert (view / "files/report.bin").read_bytes() == b"preserved"
    assert not view.is_mount()

    # New data directory, placement, FUSE process and cache, same persistent owner.
    ctx = context("remount", generation=2)
    async with box(tmp_path / "second", monkeypatch, volume, [ctx]) as runtime:
        req = request(ctx)
        info = await runtime.create_session(req, ctx)
        assert info["session_generation"] != generation
        assert await runtime.download_file(req.session_id, _FILE, ctx) == b"preserved"


async def test_two_mounts_exclude_other_writers_and_fence_old_placement(
    tmp_path, monkeypatch, volume
):
    a, b = context("handoff"), context("handoff", generation=2)
    first, second = request(a), request(b)
    async with box(tmp_path / "old", monkeypatch, volume, [a]) as old:
        before = await old.create_session(first, a)
        await old.upload_file(first.session_id, _FILE, b"from first", a)
        with monkeypatch.context() as new_env:
            async with box(tmp_path / "new", new_env, volume, [b]) as new:
                with pytest.raises(BoxSessionConflictError, match="writer"):
                    await new.create_session(second, b)
                assert new.backends[0].started_sessions == 0
                assert (await new.get_capacity(b))["used"] == 0
                assert (
                    await old.download_file(first.session_id, _FILE, a) == b"from first"
                )
                assert await old.finish_durable_turn(
                    first.session_id,
                    before["session_generation"],
                    first.durable_turn_id,
                )
                # Warm the old client's metadata cache immediately before handoff.
                with new_env.context() as old_env:
                    old_env.setenv("LANGBOT_BOX_JUICEFS_ROOT", str(tmp_path / "old"))
                    assert (await old.get_durable_workspace("assistant", a))["exists"]
                after = await new.create_session(second, b)
                assert (
                    await new.download_file(second.session_id, _FILE, b)
                    == b"from first"
                )
                await new.upload_file(second.session_id, _FILE, b"from second", b)
                assert await new.finish_durable_turn(
                    second.session_id,
                    after["session_generation"],
                    second.durable_turn_id,
                )
                # Test the generation fence while the second mount is idle, not its writer lock.
                with new_env.context() as old_env:
                    old_env.setenv("LANGBOT_BOX_JUICEFS_ROOT", str(tmp_path / "old"))
                    with pytest.raises(
                        BoxSessionConflictError, match="newer placement"
                    ):
                        await old.create_session(request(a), a)
                    with pytest.raises(
                        BoxSessionConflictError, match="newer placement"
                    ):
                        await old.delete_durable_workspace(first, a)
                    # Move back to the first client before its old file entry would expire.
                    c = context("handoff", generation=3)
                    third = request(c)
                    await old.create_session(third, c)
                    assert (
                        await old.download_file(third.session_id, _FILE, c)
                        == b"from second"
                    )


async def test_stale_reset_cannot_stop_active_new_placement(
    tmp_path, monkeypatch, volume
):
    stale, current = context("reset"), context("reset", generation=2)
    async with box(tmp_path / "shared", monkeypatch, volume, [current]) as runtime:
        req = request(current)
        await runtime.create_session(req, current)
        await runtime.upload_file(req.session_id, _FILE, b"current", current)
        with pytest.raises(BoxSessionConflictError, match="placement"):
            await runtime.delete_durable_workspace(request(stale), stale)
        assert runtime.backends[0].stopped_sessions == 0
        assert (await runtime.get_capacity(current))["used"] == 1
        assert await runtime.download_file(req.session_id, _FILE, current) == b"current"


async def test_orphan_marker_blocks_reopen_and_reset(tmp_path, monkeypatch, volume):
    ctx = context("unclean")
    root = tmp_path / "mounts"
    async with box(root, monkeypatch, volume, [ctx]) as runtime:
        req = request(ctx)
        info = await runtime.create_session(req, ctx)
        view = root / runtime._durable_owner(ctx, "assistant")
        marker = view / ".langbot-active"
        active = marker.read_bytes()
        await runtime.upload_file(req.session_id, _FILE, b"retained", ctx)
        assert await runtime.finish_durable_turn(
            req.session_id, info["session_generation"], req.durable_turn_id
        )
        assert not marker.exists()

        # Reproduce the on-disk state after an unclean exit without an open flock.
        marker.write_bytes(active)
        with pytest.raises(BoxSessionConflictError):
            await runtime.create_session(request(ctx), ctx)
        with pytest.raises(BoxSessionConflictError):
            await runtime.delete_durable_workspace(request(ctx), ctx)
        assert marker.read_bytes() == active
        assert (view / "files/report.bin").read_bytes() == b"retained"
        assert runtime.backends[0].started_sessions == 1


async def test_native_quota_on_new_directories_and_after_reset(
    tmp_path, monkeypatch, volume
):
    ctx = context("quota")
    root = tmp_path / "mounts"
    async with box(root, monkeypatch, volume, [ctx]) as runtime:
        for after_reset in (False, True):
            req = request(ctx)
            if after_reset:
                await runtime.delete_durable_workspace(req, ctx)
            await runtime.create_session(req, ctx)
            # A quota visible at the mount root can take time to reach a new files/
            # subtree. The first guest write must already be subject to that quota.
            path = (
                root / runtime._durable_owner(ctx, "assistant") / "files/child/nested"
            )
            path.mkdir(parents=True)
            with pytest.raises(OSError) as denied:
                with (path / "too-large").open("wb") as f:
                    f.seek(65 * 1024**2)
                    f.write(b"x")
                    f.flush()
                    os.fsync(f.fileno())
            assert denied.value.errno == errno.EDQUOT


async def test_reset_preserves_other_tenant_and_mount(tmp_path, monkeypatch, volume):
    a, b = context("tenant-a"), context("tenant-b")
    root = tmp_path / "mounts"
    async with box(root, monkeypatch, volume, [a, b]) as runtime:
        first, other = request(a), request(b)
        for ctx, req, data in [(a, first, b"one"), (b, other, b"two")]:
            await runtime.create_session(req, ctx)
            await runtime.upload_file(req.session_id, _FILE, data, ctx)
        assert await runtime.download_file(first.session_id, _FILE, a) == b"one"
        assert not await runtime.delete_durable_workspace(first, a, only_if_asleep=True)
        await runtime.delete_session(first.session_id)
        assert await runtime.delete_durable_workspace(first, a, only_if_asleep=True)
        owner = runtime._durable_owner(a, "assistant")
        view = root / owner
        assert (
            view.is_mount() and (view / ".langbot-owner").read_text().strip() == owner
        )
        assert not (view / "files").exists()
        assert not (await runtime.get_durable_workspace("assistant", a))["exists"]
        await runtime.create_session(request(a), a)
        assert not any((view / "files").iterdir())
        assert await runtime.download_file(other.session_id, _FILE, b) == b"two"


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"missing": True}, "mount"),
        ({"default_cache": True}, "cache"),
        ({"marker": "f" * 40}, "owner mismatch"),
        ({"capacity": "128M"}, "quotas"),
        ({"inodes": 4001}, "quotas"),
    ],
    ids=["unmounted", "default-cache", "wrong-owner", "oversized", "too-many-inodes"],
)
async def test_invalid_volume_fails_closed(
    tmp_path, monkeypatch, volume, options, reason
):
    ctx = context("bad-" + next(iter(options)))
    root = tmp_path / "mounts"
    async with box(root, monkeypatch, volume, [ctx], **options) as runtime:
        with pytest.raises(BoxValidationError, match=reason):
            await runtime.create_session(request(ctx), ctx)
        assert runtime.backends[0].started_sessions == 0
        assert (await runtime.get_capacity(ctx))["used"] == 0
        assert not (root / runtime._durable_owner(ctx, "assistant") / "files").exists()
