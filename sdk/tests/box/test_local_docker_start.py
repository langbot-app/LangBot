"""Exercise Runtime and Docker startup with a real directory and simulated CLI replies."""

from contextlib import asynccontextmanager
import logging
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.box.backend import DockerBackend, _CommandResult
from langbot_plugin.box.errors import BoxError
from langbot_plugin.box.runtime import BoxRuntime

from .test_durable_workspace import context, spec, stop


LOG = logging.getLogger(__name__)
AGENT = "agent-" + "e" * 26


@asynccontextmanager
async def docker_runtime(tmp_path, monkeypatch, run):
    monkeypatch.delenv("LANGBOT_BOX_CONFIG", raising=False)
    backend = DockerBackend(LOG)
    monkeypatch.setattr(backend, "is_available", AsyncMock(return_value=True))
    monkeypatch.setattr(backend, "_run_command", run)
    rt = BoxRuntime(
        LOG, backends=[backend], instance_id="test-box", data_dir=tmp_path / "data"
    )
    rt.init({"backend": "docker"})
    await rt.initialize()
    try:
        yield rt
    finally:
        await stop(rt)


@pytest.mark.parametrize("startup", ["lost", "timeout"])
async def test_unconfirmed_docker_writer_blocks_owner_until_recovery(
    tmp_path, monkeypatch, startup
):
    ctx = context()
    req = spec(ctx, AGENT, durable_workspace=AGENT, durable_turn_id="1" * 32)
    other = spec(
        ctx, AGENT + "-limits-new", durable_workspace=AGENT, durable_turn_id="2" * 32
    )
    launches = []
    live = set()

    async def run(args, **kwargs):
        if args[1] == "run":
            name = args[args.index("--name") + 1]
            launches.append(name)
            live.add(name)
            if len(launches) == 1:
                assert marker.read_text().strip() == name
                if startup == "lost":
                    raise BoxError("lost reply")
                return _CommandResult(-1, "", "", timed_out=True)
        elif args[1] == "rm":
            if args[-1] == launches[0]:
                return _CommandResult(-1, "", "", timed_out=True)
            live.discard(args[-1])
        return _CommandResult(0, "", "")

    async with docker_runtime(tmp_path, monkeypatch, run) as rt:
        path = rt._durable_path(ctx, AGENT)
        marker = path.with_suffix(".docker-start")
        with pytest.raises(BoxError, match="lost reply|timed out"):
            await rt.create_session(req, ctx)
        assert (await rt.get_capacity(ctx))["used"] == 1
        assert marker.read_text().strip() == launches[0]
        for retry in (req, other):
            with pytest.raises(BoxError, match="fenced"):
                await rt.create_session(retry, ctx)
        with pytest.raises(BoxError, match="fenced"):
            await rt.delete_durable_workspace(other, ctx, only_if_asleep=True)
        assert len(launches) == len(live) == 1
        # Another owner can still start and stop normally.
        peer = spec(ctx)
        await rt.create_session(peer, ctx)
        await rt.delete_session(peer.session_id)
        assert live == {launches[0]}

    async with docker_runtime(tmp_path, monkeypatch, run) as rt:
        with pytest.raises(BoxError, match="fenced"):
            await rt.create_session(other, ctx)
        assert len(launches) == 2
        # Simulate the operator verifying that the recorded writer has stopped.
        live.remove(marker.read_text().strip())
        marker.unlink()
        await rt.create_session(other, ctx)
        assert len(live) == 1 and not marker.exists()
    assert not live


@pytest.mark.parametrize("failure", ["removed", "rejected", "cleanup_error", "no_cli"])
async def test_local_start_retry_requires_confirmed_cleanup(
    tmp_path, monkeypatch, failure
):
    ctx = context()
    req = spec(ctx)
    launches = []

    async def run(args, **kwargs):
        if args[1] == "run":
            launches.append(args[args.index("--name") + 1])
            if len(launches) == 1:
                if failure == "no_cli":
                    raise FileNotFoundError("docker missing")
                if failure == "rejected":
                    return _CommandResult(125, "", "unknown image")
                raise BoxError("original start error")
        elif args[1] == "rm" and len(launches) == 1:
            if failure == "no_cli":
                raise FileNotFoundError("docker missing")
            if failure == "rejected":
                return _CommandResult(1, "", "no such container")
            if failure == "cleanup_error":
                raise OSError("daemon unavailable")
        return _CommandResult(0, "", "")

    async with docker_runtime(tmp_path, monkeypatch, run) as rt:
        marker = rt._durable_path(ctx, "assistant").with_suffix(".docker-start")
        with pytest.raises(
            FileNotFoundError if failure == "no_cli" else BoxError,
            match="original start error|unknown image|docker missing",
        ):
            await rt.create_session(req, ctx)
        if failure == "cleanup_error":
            assert marker.read_text().strip() == launches[0]
            with pytest.raises(BoxError, match="fenced"):
                await rt.create_session(req, ctx)
            assert len(launches) == 1
        else:
            assert not marker.exists()
            assert (await rt.get_capacity(ctx))["used"] == 0
            await rt.create_session(req, ctx)
            assert len(launches) == 2 and not marker.exists()


async def test_reconciled_start_retires_only_the_durable_marker(tmp_path, monkeypatch):
    ctx = context()
    req = spec(ctx)
    launches = []

    async def run(args, **kwargs):
        if args[1] == "run":
            launches.append(args[args.index("--name") + 1])
            raise BoxError("lost reply")
        if args[1] == "rm":
            return _CommandResult(-1, "", "", timed_out=True)
        if args[1] == "inspect":
            assert args[-1] == launches[0]
            return _CommandResult(0, "exited", "")
        return _CommandResult(0, "", "")

    async with docker_runtime(tmp_path, monkeypatch, run) as rt:
        path = rt._durable_path(ctx, "assistant")
        path.mkdir(parents=True, exist_ok=True)
        (path / "keep").write_text("durable")
        with pytest.raises(BoxError, match="lost reply"):
            await rt.create_session(req, ctx)
        await rt.stop_background_reaper()
        await rt._reconcile_failed_starts()
        assert not rt._failed_start_workspaces
        assert not path.with_suffix(".docker-start").exists()
        assert (path / "keep").read_text() == "durable"


@pytest.mark.parametrize(
    ("timed_out", "stderr", "expected"),
    [
        (
            True,
            "Unable to find image 'registry.example/sandbox:latest' locally\r\nsecret-marker",
            "not available locally",
        ),
        (
            True,
            "Unable to find image 'registry.example/sandbox:latest' locally\n"
            "Status: Downloaded newer image for registry.example/sandbox:latest",
            "not available locally",
        ),
        (True, "secret-marker", "Docker workspace startup timed out"),
        (
            False,
            "Unable to find image 'registry.example/sandbox:latest' locally\n"
            "docker: failed to resolve reference via private host secret-marker",
            "could not retrieve",
        ),
        (
            False,
            "Unable to find image 'registry.example/sandbox:latest' locally\n"
            "Status: Downloaded newer image for registry.example/sandbox:latest\n"
            "docker: mount denied",
            "mount denied",
        ),
        (
            False,
            "docker: Error response from daemon: pull access denied for secret-marker",
            "registry access",
        ),
        (
            False,
            "docker: Error response from daemon: manifest unknown: secret-marker",
            "manifest",
        ),
        (
            False,
            "docker: Error response from daemon: No such image: secret-marker",
            "not available locally",
        ),
    ],
)
async def test_workspace_exec_preserves_safe_start_diagnostics(
    tmp_path, monkeypatch, timed_out, stderr, expected
):
    ctx = context()
    req = spec(ctx)
    req.cmd = "printf '%s' $((123 + 456))"
    calls = []

    async def run(args, **kwargs):
        calls.append(args[1])
        if args[1] == "run":
            assert kwargs["timeout_sec"] == 30
            return _CommandResult(-1 if timed_out else 125, "", stderr, timed_out)
        assert args[1] != "exec", "A rejected start must not execute the request"
        return _CommandResult(0, "", "")

    async with docker_runtime(tmp_path, monkeypatch, run) as rt:
        with pytest.raises(BoxError) as exc:
            await rt.execute(req, action_context=ctx)
        message = str(exc.value)
        assert expected in message
        assert "secret-marker" not in message
        if timed_out:
            assert "timed out" in message and "pull failed" not in message
        assert "rm" in calls
        assert (await rt.get_capacity(ctx))["used"] == 0
