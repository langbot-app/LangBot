"""Run inside a container with only Docker socket and same-path host_root binds.

Set LANGBOT_TEST_BOX_SHARED_ROOT to that shared root to enable this acceptance
test. The runtime's private /tmp is deliberately not shared with the daemon.

Manual acceptance on a disposable Docker host, from the repository root::

    docker build -f tests/e2e/Dockerfile.box-socket -t langbot-box-socket-test .
    docker pull alpine:3.21
    shared_root=$(mktemp -d)
    docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
        -v "$shared_root:$shared_root" \
        -e LANGBOT_TEST_BOX_SHARED_ROOT="$shared_root" langbot-box-socket-test
"""

import asyncio
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import tempfile
import zipfile

import pytest

from langbot_plugin.box.backend import DockerBackend
from langbot_plugin.box.models import (
    ARTIFACT_MOUNT_ROOT,
    BoxArtifactDescriptor,
    BoxArtifactMountSpec,
    BoxSpec,
)
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.entities.io.context import ActionContext

pytestmark = pytest.mark.skipif(
    not os.environ.get("LANGBOT_TEST_BOX_SHARED_ROOT"),
    reason="requires a container with host Docker socket and same-path shared root",
)


def _artifact_zip(files: dict[str, bytes]) -> tuple[BoxArtifactDescriptor, bytes]:
    import stat

    manifest = {
        "algorithm": "sha256-tree-v1",
        "files": [
            {
                "path": path,
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
                "executable": path.endswith(".sh"),
            }
            for path, body in sorted(files.items())
        ],
        "total_bytes": sum(map(len, files.values())),
    }
    canonical = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            member = zipfile.ZipInfo(name)
            member.external_attr = (stat.S_IFREG | 0o644) << 16
            zf.writestr(member, data)
    raw = buf.getvalue()
    return (
        BoxArtifactDescriptor(
            content_digest="sha256:" + hashlib.sha256(canonical).hexdigest(),
            manifest=manifest,
            archive_size=len(raw),
            archive_sha256=hashlib.sha256(raw).hexdigest(),
        ),
        raw,
    )


def test_private_tmp_and_shared_root_with_real_docker():
    assert Path("/.dockerenv").exists(), "Run this test inside the Box container"
    root = Path(os.environ["LANGBOT_TEST_BOX_SHARED_ROOT"])
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="socket-test-") as shared:
        asyncio.run(_exercise(Path(shared)))


async def _exercise(shared):
    logger = logging.getLogger(__name__)
    context = ActionContext(
        instance_uuid="socket-test-instance",
        workspace_uuid="socket-test-workspace",
        placement_generation=1,
    )
    backend = DockerBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend], data_dir=shared)
    runtime.init(
        {
            "backend": "docker",
            "docker": {"cpu_limit_enabled": False},
        }
    )
    await runtime.initialize()
    image = os.environ.get("LANGBOT_TEST_BOX_IMAGE", "alpine:3.21")
    empty = BoxSpec(
        session_id="socket-mounts",
        image=image,
        cmd="printf ready",
        network="off",
    )
    cache = None
    try:
        # Creating a Box with no packages must still work with a private /tmp.
        result = await runtime.execute(empty, context)
        assert result.ok and result.stdout == "ready", result.stderr
        session = runtime.get_sessions()[0]
        backend_id = session["backend_session_id"]
        cache = Path(backend._artifact_roots[backend_id])
        assert (
            cache.parent == (shared / "docker-artifacts").resolve() and cache.is_dir()
        )
        inspection = await backend._run_command(
            ["docker", "inspect", backend_id], timeout_sec=10, check=True
        )
        container = json.loads(inspection.stdout)[0]
        assert container["HostConfig"]["ReadonlyRootfs"]
        mounts = container["Mounts"]
        workspace_mount = next(m for m in mounts if m["Destination"] == "/workspace")
        owned_path = runtime._sessions["socket-mounts"].info.host_path
        assert workspace_mount["Source"] == owned_path and workspace_mount["RW"]
        artifact_mount = next(
            m for m in mounts if m["Destination"] == ARTIFACT_MOUNT_ROOT
        )
        assert artifact_mount["Source"] == str(cache) and not artifact_mount["RW"]

        # Prepared artifacts are staged into the daemon-visible cache;
        # adding one must preserve the already-created sandbox and its state.
        state = await runtime.execute(
            empty.model_copy(update={"cmd": "printf kept >/tmp/state"}), context
        )
        assert state.ok, state.stderr
        descriptor, archive = _artifact_zip({"value": b"package"})
        await runtime.prepare_artifact(descriptor, archive, context)
        mount = BoxArtifactMountSpec(content_digest=descriptor.content_digest)
        mounted = empty.model_copy(
            update={
                "artifact_mounts": [mount],
                "cmd": f"cat {mount.mount_path}/value /tmp/state",
            }
        )
        result = await runtime.execute(mounted, context)
        assert result.ok and result.stdout == "packagekept", result.stderr
        assert runtime.get_sessions()[0]["backend_session_id"] == backend_id
        denied = await runtime.execute(
            mounted.model_copy(
                update={"cmd": f"printf changed >{mount.mount_path}/value"}
            ),
            context,
        )
        assert not denied.ok
    finally:
        await runtime.shutdown()
    assert cache is not None and not cache.exists()
