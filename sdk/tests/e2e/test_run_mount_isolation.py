"""Opt-in real backend acceptance: LANGBOT_REAL_BOX_TESTS=1 pytest this file."""

import asyncio
import hashlib
import io
import logging
import os
import zipfile

import pytest

from langbot_plugin.box.backend import CLISandboxBackend
from langbot_plugin.box.errors import BoxValidationError
from langbot_plugin.box.models import (
    BoxArtifactDescriptor,
    BoxArtifactMountSpec,
    BoxManagedProcessSpec,
    BoxMountSpec,
    BoxSpec,
)
from langbot_plugin.box.nsjail_backend import NsjailBackend
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.entities.io.context import ActionContext

pytestmark = pytest.mark.skipif(
    os.environ.get("LANGBOT_REAL_BOX_TESTS") != "1",
    reason="requires real nsjail and Docker",
)


def _artifact_zip(files: dict[str, bytes]) -> tuple[BoxArtifactDescriptor, bytes]:
    import json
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


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_name", ["nsjail", "docker"])
async def test_shared_box_keeps_state_and_pinned_packages(tmp_path, backend_name):
    logger = logging.getLogger(__name__)
    context = ActionContext(
        instance_uuid="real-box-instance",
        workspace_uuid="real-box-workspace",
        placement_generation=1,
    )
    backend = (
        NsjailBackend(logger, base_dir=str(tmp_path / "sessions"))
        if backend_name == "nsjail"
        else CLISandboxBackend(logger, "docker", "docker")
    )
    runtime = BoxRuntime(logger, backends=[backend], data_dir=tmp_path / "box-data")
    parent = os.environ.get("LANGBOT_NSJAIL_CGROUP_V1_PARENT")
    if backend_name == "nsjail" and parent:
        runtime.init({"backend": backend_name, "nsjail": {"cgroup_v1_parent": parent}})
    await runtime.initialize()
    mounts = {}
    for version in ("v1", "v2"):
        descriptor, raw = _artifact_zip({"value": version.encode()})
        await runtime.prepare_artifact(descriptor, raw, context)
        mounts[version] = BoxArtifactMountSpec(content_digest=descriptor.content_digest)
    empty = BoxSpec(
        session_id="shared",
        image=os.environ.get("LANGBOT_TEST_BOX_IMAGE", "alpine:latest"),
        network="off",
        timeout_sec=20,
    )

    def spec(version, command=None):
        return empty.model_copy(
            update={
                "artifact_mounts": [mounts[version]],
                "cmd": command
                or f"cat {mounts[version].mount_path}/value; cat /tmp/retained",
            }
        )

    try:
        first = await runtime.execute(
            empty.model_copy(update={"cmd": "printf state >/tmp/retained"}),
            context,
        )
        assert first.ok, first.stderr
        backend_id = runtime.get_sessions()[0]["backend_session_id"]
        await runtime.start_managed_process(
            "shared", BoxManagedProcessSpec(command="sleep", args=["120"])
        )
        results = await asyncio.gather(
            *(runtime.execute(spec(v), context) for v in ("v1", "v2", "v1", "v2"))
        )
        assert [r.stdout for r in results] == [
            "v1state",
            "v2state",
            "v1state",
            "v2state",
        ]
        assert all(r.ok for r in results)
        assert runtime.get_sessions()[0]["backend_session_id"] == backend_id
        assert runtime.get_managed_process("shared")["status"] == "running"
        denied = await runtime.execute(
            spec("v1", f"printf changed >{mounts['v1'].mount_path}/value"),
            context,
        )
        assert not denied.ok
        assert (await runtime.execute(spec("v1"), context)).stdout == "v1state"
        assert (
            await runtime.execute(
                empty.model_copy(update={"cmd": "cat /tmp/retained"}), context
            )
        ).stdout == "state"
        if backend_name == "docker":
            changed = empty.model_copy(
                update={
                    "cmd": "true",
                    "extra_mounts": [
                        BoxMountSpec(host_path=str(tmp_path), mount_path="/different")
                    ],
                }
            )
            with pytest.raises(BoxValidationError, match="not host paths"):
                await runtime.execute(changed, context)
            assert runtime.get_managed_process("shared")["status"] == "running"
    finally:
        await runtime.shutdown()
