"""Exercise Runtime and Docker startup with a real directory and simulated CLI replies."""

from contextlib import asynccontextmanager
import json
import logging
import os
import sys
from unittest.mock import AsyncMock, Mock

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


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux bind ownership")
@pytest.mark.parametrize(
    "security", ["ordinary", "rootless", "timeout", "image-timeout"]
)
async def test_checkpoint_assistant_docker_user(tmp_path, monkeypatch, security):
    launches, probes = [], []

    async def run(args, **kwargs):
        if args[1] == "info":
            probes.append(args)
            return _CommandResult(
                0, f'["name={security}"]', "", timed_out=security == "timeout"
            )
        if args[1:3] == ["image", "inspect"]:
            return _CommandResult(-1, "", "", timed_out=True)
        if args[1] == "run":
            launches.append(args)
        return _CommandResult(0, "", "")

    ctx = context()
    async with docker_runtime(tmp_path, monkeypatch, run) as rt:
        rt._box_config["assistant_workspace_checkpoints"] = True
        monkeypatch.setattr(os, "geteuid", lambda: 1008)
        scan = Mock(return_value=security == "image-timeout")
        monkeypatch.setattr("langbot_plugin.box.file_io.legacy_workspace_files", scan)
        if security.endswith("timeout"):
            failure = "identity probe" if security == "timeout" else "image inspection"
            path = rt._durable_path(ctx, "assistant")
            with pytest.raises(BoxError, match=f"{failure} timed out"):
                await rt.create_session(spec(ctx), ctx)
            assert not launches
            assert not path.with_suffix(".docker-start").exists()
            assert not path.with_suffix(".docker-owner").exists()
            assert (await rt.get_capacity(ctx))["used"] == 0
            return
        await rt.create_session(spec(ctx), ctx)
        await rt.delete_session(spec(ctx).session_id)
        await rt.create_session(spec(ctx), ctx)
        assert len(launches) == 2 and len(probes) == 1
        args = launches[-1]
        if security == "ordinary":
            scan.assert_called_once()
            assert args[args.index("--user") + 1] == f"1008:{os.getegid()}"
        else:
            scan.assert_not_called()
            assert "--user" not in args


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


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux bind ownership")
@pytest.mark.parametrize(
    "failure",
    [
        "identity-timeout",
        "image-timeout",
        "helper-timeout",
        "helper-unconfirmed",
        "run-timeout",
        "run-rejected",
    ],
)
async def test_checkpoint_migration_and_start_diagnostics(
    tmp_path, monkeypatch, failure
):
    # Exercise the migration helper, both cleanup paths and the real startup
    # classification with an isolated workspace and synthetic Docker receipts.
    cold = (
        "Unable to find image 'private-registry/sandbox:latest' locally\nsecret-marker"
    )
    image_id = "sha256:" + "a" * 64
    commands = []
    helper_name = None
    helper_live = False
    ctx = context()
    request = spec(ctx)

    async def run(args, *, timeout_sec, check):
        nonlocal helper_name, helper_live
        command = args[1]
        if command == "ps" and "label=langbot.box=true" in args:
            assert timeout_sec == 10 and not check
            return _CommandResult(0, "", "")
        commands.append(command)
        if command == "info":
            assert timeout_sec == 5
            if failure == "identity-timeout":
                return _CommandResult(-1, "", cold, timed_out=True)
            return _CommandResult(0, '["name=seccomp"]', "")
        if args[1:3] == ["image", "inspect"]:
            assert timeout_sec == 5
            if failure == "image-timeout":
                return _CommandResult(-1, "", cold, timed_out=True)
            return _CommandResult(0, json.dumps([{"Id": image_id, "Config": {}}]), "")
        if command == "create":
            assert timeout_sec == 10
            helper_name = args[args.index("--name") + 1]
            assert marker.read_text().strip() == helper_name
            assert args[args.index("--pull") + 1] == "never"
            assert "CHOWN" in args
            helper_live = True
            return _CommandResult(0, "helper-id", "")
        if command == "inspect":
            assert helper_live and args[-1] == helper_name
            if "-f" in args:
                return _CommandResult(0, "running", "")
            assert timeout_sec == 5
            receipt = {
                "Image": image_id,
                "Mounts": [
                    {
                        "Type": "bind",
                        "Source": str(path),
                        "Destination": "/workspace",
                        "RW": True,
                    }
                ],
            }
            return _CommandResult(0, json.dumps([receipt]), "")
        if command == "start":
            assert timeout_sec == 30 and helper_live
            if failure.startswith("helper-"):
                return _CommandResult(-1, "", cold, timed_out=True)
            return _CommandResult(0, "", "")
        if command == "rm":
            assert timeout_sec == 20 and args[-1] == helper_name
            if failure == "helper-unconfirmed":
                return _CommandResult(-1, "", "", timed_out=True)
            helper_live = False
            return _CommandResult(0, "", "")
        if command == "ps":
            assert timeout_sec == 5
            return _CommandResult(0, helper_name if helper_live else "", "")
        if command == "run":
            assert not helper_live and args[args.index("--name") + 1] == helper_name
            assert marker.read_text().strip() == helper_name
            assert timeout_sec == 30 and not check
            assert args[args.index("--user") + 1] == f"1008:{os.getegid()}"
            if failure == "run-timeout":
                return _CommandResult(-1, "", cold, timed_out=True)
            assert failure == "run-rejected"
            return _CommandResult(
                125, "", "docker: pull access denied for secret-marker"
            )
        raise AssertionError(f"Unexpected Docker command: {command}")

    async with docker_runtime(tmp_path, monkeypatch, run) as rt:
        rt._box_config["assistant_workspace_checkpoints"] = True
        monkeypatch.setattr(os, "geteuid", lambda: 1008)
        monkeypatch.setattr(
            "langbot_plugin.box.file_io.legacy_workspace_files", Mock(return_value=True)
        )
        path = rt._durable_path(ctx, "assistant")
        path.mkdir(parents=True, exist_ok=True)
        marker = path.with_suffix(".docker-start")
        (path / "keep").write_text("durable")
        with pytest.raises(BoxError) as exc:
            await rt.execute(request, action_context=ctx)
        message = str(exc.value)
        assert "secret-marker" not in message and "private-registry" not in message
        expected = {
            "identity-timeout": "Docker workspace identity probe timed out",
            "image-timeout": "Workspace image inspection timed out",
            "helper-timeout": "Workspace cleanup helper failed or timed out",
            "helper-unconfirmed": "Workspace cleanup container has not stopped",
            "run-timeout": "Docker workspace startup timed out after 30 seconds.",
            "run-rejected": "Docker could not pull the sandbox image.",
        }[failure]
        assert expected in message
        if failure.startswith("run-"):
            assert commands == [
                "info",
                "image",
                "create",
                "inspect",
                "start",
                "rm",
                "ps",
                "run",
                "rm",
            ]
            if failure == "run-timeout":
                assert "attempted a pull" in message
        else:
            assert "run" not in commands and "attempted a pull" not in message
        assert (path / "keep").read_text() == "durable"
        if failure == "helper-unconfirmed":
            assert helper_live and marker.read_text().strip() == helper_name
            assert (await rt.get_capacity(ctx))["used"] == 1
            with pytest.raises(BoxError, match="fenced"):
                await rt.create_session(request, ctx)
        else:
            assert not helper_live and not marker.exists()
            assert (await rt.get_capacity(ctx))["used"] == 0
