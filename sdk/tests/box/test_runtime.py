"""Unit tests for the BoxRuntime session manager.

These tests inject a fake backend implementing the ``BaseSandboxBackend``
interface, so they exercise the real ``BoxRuntime`` logic (config handling,
session create/reuse, compatibility checks, expiry/reaping, execute flow,
status, backend selection) without Docker, nsjail, or E2B.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
from unittest import mock

import pytest

from langbot_plugin.box import timeout_retirement
from langbot_plugin.box.backend import (
    BaseSandboxBackend,
    DockerBackend,
    VolumeSandboxBackend,
)
from langbot_plugin.box.errors import (
    BoxBackendUnavailableError,
    BoxCapacityExceededError,
    BoxError,
    BoxExecutionOutcomeUnknownError,
    BoxManagedProcessNotFoundError,
    BoxSessionConflictError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxValidationError,
)
from langbot_plugin.box.models import (
    BoxArtifactMountSpec,
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxManagedProcessSpec,
    BoxManagedProcessStatus,
    BoxMountSpec,
    BoxHostMountMode,
    BoxSessionInfo,
    BoxSpec,
)
from langbot_plugin.box.start_recovery import StartProbeResult
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.session_acquisition import _compute_extra_mounts_key
from langbot_plugin.box.workspace_storage import LocalWorkspace
from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.utils import perf
from langbot_plugin.utils.log import log_scope

_UTC = dt.timezone.utc
_CTX = ActionContext(
    instance_uuid="test-instance",
    workspace_uuid="test-workspace",
    placement_generation=1,
)


@pytest.fixture(autouse=True)
def _isolate_runtime_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_session_mount_signature_includes_content_digest():
    def key(digest: str):
        return _compute_extra_mounts_key(
            BoxSpec(
                session_id="revision-session",
                extra_mounts=[
                    BoxMountSpec(
                        host_path="/tmp/revision",
                        mount_path="/workspace/.skills/demo",
                        mode=BoxHostMountMode.READ_ONLY,
                        content_digest=digest,
                    )
                ],
            )
        )

    assert key("sha256:" + "1" * 64) != key("sha256:" + "2" * 64)


def _make_artifact(files: dict[str, bytes]):
    import io
    import stat
    import zipfile
    from langbot_plugin.box.models import BoxArtifactDescriptor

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
            member.external_attr = (
                stat.S_IFREG | (0o755 if name.endswith(".sh") else 0o644)
            ) << 16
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


@pytest.mark.anyio
async def test_execution_scoped_mounts_preserve_shared_session(logger, tmp_path):
    backend = FakeBackend(logger)
    backend.execution_scoped_mounts = True
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def controlled_exec(
        session: BoxSessionInfo,
        spec: BoxSpec,
    ) -> BoxExecutionResult:
        backend.exec_calls.append((session.backend_session_id, spec.cmd))
        if spec.cmd == "v1":
            first_started.set()
            await release_first.wait()
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=backend.name,
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout=spec.cmd,
            stderr="",
            duration_ms=1,
        )

    backend.exec = controlled_exec
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], data_dir=tmp_path / "box")
    await runtime.initialize()

    d1, content1 = _make_artifact({"README.md": b"v1"})
    d2, content2 = _make_artifact({"README.md": b"v2"})
    await runtime.prepare_artifact(d1, content1, _CTX)
    await runtime.prepare_artifact(d2, content2, _CTX)

    def spec(command: str, digest: str) -> BoxSpec:
        return _make_spec(
            "revision-session",
            cmd=command,
            artifact_mounts=[BoxArtifactMountSpec(content_digest=digest)],
        )

    first_task = asyncio.create_task(
        runtime.execute(spec("v1", d1.content_digest), _CTX)
    )
    await asyncio.wait_for(first_started.wait(), timeout=1)
    queued_task = asyncio.create_task(
        runtime.execute(spec("queued-v1", d1.content_digest), _CTX)
    )
    await _wait_until(lambda: runtime._active_exec_counts["revision-session"] == 2)
    second_task = asyncio.create_task(
        runtime.execute(spec("v2", d2.content_digest), _CTX)
    )
    await asyncio.sleep(0.05)

    assert not queued_task.done()
    assert not second_task.done()
    backend.stop_session.assert_not_awaited()

    release_first.set()
    results = await asyncio.wait_for(
        asyncio.gather(first_task, queued_task, second_task, return_exceptions=True),
        timeout=2,
    )

    assert isinstance(results[1], BoxExecutionResult), repr(results[1])
    assert [result.stdout for result in results] == ["v1", "queued-v1", "v2"]
    assert backend.exec_calls == [
        ("fake-1", "v1"),
        ("fake-1", "queued-v1"),
        ("fake-1", "v2"),
    ]
    backend.stop_session.assert_not_awaited()
    await runtime.stop_background_reaper()
    await runtime.shutdown()


@pytest.fixture
def logger():
    return logging.getLogger("test.box.runtime")


class FakeBackend(BaseSandboxBackend):
    """Fake backend with AsyncMock-style hooks for BoxRuntime tests.

    Each created session gets a unique ``backend_session_id`` so reuse vs
    recreate can be asserted by inspecting returned info.
    """

    def __init__(
        self,
        logger: logging.Logger,
        name: str = "fake",
        available: bool = True,
    ):
        super().__init__(logger)
        self.name = name
        self._available = available
        self._alive = True
        self.started_sessions = 0
        self.stopped_sessions = 0
        self.exec_calls: list[tuple[str, str]] = []
        # Result returned by exec(); overridable per-test.
        self.exec_status = BoxExecutionStatus.COMPLETED
        self.exec_exit_code: int | None = 0
        self.initialize_calls = 0
        # Wrap call-tracked methods in AsyncMock so tests can assert on them.
        # These shadow the concrete class-level methods defined below (which
        # satisfy the ABC's abstractmethod requirement at class definition).
        self.is_available = mock.AsyncMock(side_effect=self._is_available)
        self.is_session_alive = mock.AsyncMock(side_effect=self._is_session_alive)
        self.stop_session = mock.AsyncMock(side_effect=self._stop_session)

    async def initialize(self):
        self.initialize_calls += 1

    # Concrete class-level implementations of the abstract methods so the
    # class is instantiable. Instances replace these with AsyncMocks (above)
    # that delegate to the matching ``_`` helpers.
    probe_result = StartProbeResult.UNKNOWN

    async def probe_failed_start(self, attempt):
        return self.probe_result

    async def is_available(self) -> bool:
        return await self._is_available()

    async def stop_session(self, session: BoxSessionInfo):
        await self._stop_session(session)

    async def _is_available(self) -> bool:
        return self._available

    async def start_session(self, spec: BoxSpec) -> BoxSessionInfo:
        self.started_sessions += 1
        now = dt.datetime.now(_UTC)
        return BoxSessionInfo(
            session_id=spec.session_id,
            backend_name=self.name,
            backend_session_id=f"{self.name}-{self.started_sessions}",
            image=spec.image,
            network=spec.network,
            host_path=spec.host_path,
            host_path_mode=spec.host_path_mode,
            mount_path=spec.mount_path,
            persistent=spec.persistent,
            cpus=spec.cpus,
            memory_mb=spec.memory_mb,
            pids_limit=spec.pids_limit,
            read_only_rootfs=spec.read_only_rootfs,
            workspace_quota_mb=spec.workspace_quota_mb,
            created_at=now,
            last_used_at=now,
        )

    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        self.exec_calls.append((session.backend_session_id, spec.cmd))
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=self.name,
            status=self.exec_status,
            exit_code=self.exec_exit_code,
            stdout="hello",
            stderr="",
            duration_ms=12,
        )

    async def _stop_session(self, session: BoxSessionInfo):
        self.stopped_sessions += 1

    async def _is_session_alive(self, session: BoxSessionInfo) -> bool:
        return self._alive

    async def start_managed_process(self, session: BoxSessionInfo, spec):
        proc = FakeProcess()
        self.last_process = proc
        return proc


class FakeProcess:
    """Minimal stand-in for asyncio.subprocess.Process.

    ``wait()`` blocks until ``finish()`` is called, so ``is_running`` stays
    True while the managed process is "running" in a test.
    """

    def __init__(self):
        self.returncode: int | None = None
        self._done = asyncio.Event()
        self.stdin = mock.Mock()
        self.stdout = None
        # No stderr stream → the drain task returns immediately.
        self.stderr = None
        self.terminate = mock.Mock(side_effect=self._terminate)
        self.kill = mock.Mock(side_effect=self._kill)

    def _terminate(self):
        # Emulate the process exiting on SIGTERM.
        self.returncode = -15
        self._done.set()

    def _kill(self):
        self.returncode = -9
        self._done.set()

    def finish(self, code: int = 0):
        self.returncode = code
        self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        return self.returncode if self.returncode is not None else 0


class _ChunkStream:
    def __init__(self, chunks: list[bytes]):
        self._chunks = list(chunks)

    async def read(self, _size: int = -1) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


def _make_spec(session_id: str = "s1", **kwargs) -> BoxSpec:
    base = {"session_id": session_id, "cmd": "echo hi", "read_only_rootfs": False}
    base.update(kwargs)
    return BoxSpec(**base)


@pytest.mark.anyio
async def test_managed_process_stderr_capture_and_logging_are_bounded():
    logger = mock.Mock(spec=logging.Logger)
    backend = FakeBackend(logger)
    process = FakeProcess()
    process.stderr = _ChunkStream([b"x" * 1000 for _ in range(8)])

    async def start_managed_process(_session, _spec):
        backend.last_process = process
        return process

    backend.start_managed_process = start_managed_process
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])

    await runtime.create_session(_make_spec("stderr"), action_context=_CTX)
    await runtime.start_managed_process(
        "stderr", BoxManagedProcessSpec(command="daemon")
    )
    await _wait_until(
        lambda: any(
            "suppressed managed-process stderr chunks" in str(call)
            for call in logger.warning.call_args_list
        )
    )

    managed = runtime._sessions["stderr"].managed_processes["default"]
    assert managed.stderr_total_len <= 4000
    detailed_logs = [
        call
        for call in logger.info.call_args_list
        if "managed process stderr:" in str(call)
    ]
    assert len(detailed_logs) == 4
    assert any("suppressed=4" in str(call) for call in logger.warning.call_args_list)

    await runtime.stop_managed_process("stderr", "default")


async def _wait_until(predicate, *, timeout: float = 1.0) -> None:
    async def _poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_poll(), timeout=timeout)


# ── construction / config handling ─────────────────────────────────────


def test_init_without_env_config_has_empty_box_config(logger):
    """No LANGBOT_BOX_CONFIG → empty parsed config."""
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[FakeBackend(logger)])
    assert runtime._box_config == {}
    assert runtime.session_ttl_sec == 300
    assert len(runtime.instance_id) == 12


def test_init_reads_langbot_box_config_env(logger):
    """LANGBOT_BOX_CONFIG env JSON is parsed into _box_config."""
    payload = {"backend": "fake", "fake": {"foo": "bar"}}
    with mock.patch("os.getenv", return_value=json.dumps(payload)):
        runtime = BoxRuntime(logger, backends=[FakeBackend(logger)])
    assert runtime._box_config == payload


def test_init_invalid_env_config_is_ignored(logger):
    """Malformed LANGBOT_BOX_CONFIG JSON is swallowed (warning) → empty config."""
    with mock.patch("os.getenv", return_value="{not valid json"):
        runtime = BoxRuntime(logger, backends=[FakeBackend(logger)])
    assert runtime._box_config == {}


def test_init_method_applies_config_and_resets_backend(logger):
    """init() merges config, applies to backends, resets backend when idle."""
    backend = FakeBackend(logger, name="fake")
    backend.configure = mock.Mock()
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
    runtime._backend = backend  # pretend already selected

    runtime.init({"backend": "fake", "fake": {"cpus": 2}})

    assert runtime._box_config["backend"] == "fake"
    backend.configure.assert_called_once_with({"cpus": 2})
    # No active sessions → backend reset so it re-selects with new config.
    assert runtime._backend is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("max_sessions", 5_001),
        ("max_sessions", True),
        ("max_managed_processes", 1_025),
        ("max_completed_processes", 10_001),
        ("max_admission_records", 250_001),
        ("max_rpc_file_bytes", 100 * 1024 * 1024 + 1),
        ("completed_process_retention_sec", 86_401),
    ],
)
def test_runtime_rejects_limits_above_hard_capacity(logger, name, value):
    payload = {"limits": {name: value}}
    with mock.patch(
        "os.getenv",
        side_effect=lambda key, default="": json.dumps(payload)
        if key == "LANGBOT_BOX_CONFIG"
        else default,
    ):
        with pytest.raises(ValueError, match=rf"box\.limits\.{name}"):
            BoxRuntime(logger, backends=[FakeBackend(logger)])


def test_runtime_config_update_is_atomic_when_limit_is_invalid(logger):
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[FakeBackend(logger)])
    original_config = dict(runtime._box_config)
    original_max_sessions = runtime.max_sessions

    with pytest.raises(ValueError, match=r"box\.limits\.max_sessions"):
        runtime.init(
            {
                "backend": "fake",
                "limits": {"max_sessions": 5_001},
            }
        )

    assert runtime._box_config == original_config
    assert runtime.max_sessions == original_max_sessions


def test_deprecated_box_config_keys_warn_and_are_ignored(logger, tmp_path, caplog):
    runtime = BoxRuntime(
        logger, backends=[FakeBackend(logger)], data_dir=tmp_path / "box"
    )
    with caplog.at_level(logging.WARNING, logger=logger.name):
        runtime.init(
            {
                "backend": "fake",
                "file_transfer_mode": "legacy",
                "workspace_mode": "shared",
                "local_mounts": {"data": str(tmp_path / "data")},
                "local": {
                    "host_root": str(tmp_path / "legacy-root"),
                    "default_workspace": "shared",
                    "allowed_mount_roots": [str(tmp_path)],
                    "skills_root": str(tmp_path / "skills"),
                },
            }
        )
    assert "file_transfer_mode" not in runtime._box_config
    assert "workspace_mode" not in runtime._box_config
    assert "local_mounts" not in runtime._box_config
    assert runtime._box_config.get("local") == {}
    for key in (
        "box.file_transfer_mode",
        "box.workspace_mode",
        "box.local_mounts",
        "box.local.host_root",
        "box.local.default_workspace",
        "box.local.allowed_mount_roots",
        "box.local.skills_root",
    ):
        assert key in caplog.text


def test_legacy_shared_workspace_directory_logs_warning_without_deleting(
    logger, tmp_path, caplog
):
    legacy_dir = tmp_path / "legacy-box" / "default" / "tenants" / "ws-old"
    legacy_dir.mkdir(parents=True)
    preserved_file = legacy_dir / "keep.txt"
    preserved_file.write_text("important")

    runtime = BoxRuntime(
        logger, backends=[FakeBackend(logger)], data_dir=tmp_path / "box"
    )
    with caplog.at_level(logging.WARNING, logger=logger.name):
        runtime.init(
            {
                "backend": "fake",
                "local": {"host_root": str(tmp_path / "legacy-box")},
            }
        )

    assert "Detected non-empty legacy shared Box workspace directory" in caplog.text
    assert preserved_file.read_text() == "important"
    assert not (tmp_path / "legacy-box" / "default" / ".created-by-runtime").exists()


def test_init_method_applies_docker_cpu_limit_config(logger):
    """box.docker.cpu_limit_enabled is forwarded to the Docker backend."""
    backend = DockerBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])

    runtime.init({"docker": {"cpu_limit_enabled": "false"}})

    assert backend.cpu_limit_enabled is False


def test_init_method_does_not_create_legacy_host_root_workspace(logger, tmp_path):
    """Deprecated box.local.host_root is ignored and never created."""
    host_root = tmp_path / "ignored-box"
    backend = FakeBackend(logger, name="fake")
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], data_dir=tmp_path / "box-data")

    runtime.init(
        {
            "backend": "fake",
            "local": {"host_root": str(host_root), "allowed_mount_roots": []},
        }
    )

    assert not (host_root / "default").exists()


@pytest.mark.anyio
async def test_init_method_keeps_backend_when_sessions_exist(logger):
    """init() must NOT reset backend while sessions are live."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("keep"), action_context=_CTX)
    runtime.init({"backend": "fake"})
    assert runtime._backend is backend
    await runtime.shutdown()


@pytest.mark.anyio
async def test_initialize_applies_config_selects_and_cleans_orphans(logger):
    """initialize() applies env config, selects backend, sets instance_id, cleans orphans."""
    backend = FakeBackend(logger, name="fake")
    backend.configure = mock.Mock()
    backend.cleanup_orphaned_containers = mock.AsyncMock()
    cfg = json.dumps({"backend": "fake", "fake": {"cpus": 1}})
    with mock.patch("os.getenv", return_value=cfg):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.initialize()

    try:
        assert runtime._backend is backend
        backend.configure.assert_called_once_with({"cpus": 1})
        assert backend.instance_id == runtime.instance_id
        backend.cleanup_orphaned_containers.assert_awaited_once_with(
            runtime.instance_id
        )
    finally:
        await runtime.stop_background_reaper()


@pytest.mark.anyio
async def test_initialize_ignores_deprecated_env_local_config(logger, tmp_path):
    host_root = tmp_path / "ignored-env-box"
    backend = FakeBackend(logger, name="fake")
    backend.cleanup_orphaned_containers = mock.AsyncMock()
    cfg = json.dumps(
        {
            "backend": "fake",
            "local": {"host_root": str(host_root), "allowed_mount_roots": []},
        }
    )

    with mock.patch("os.getenv", return_value=cfg):
        runtime = BoxRuntime(logger, backends=[backend], data_dir=tmp_path / "box-data")
        await runtime.initialize()

    try:
        assert not (host_root / "default").exists()
    finally:
        await runtime.stop_background_reaper()


@pytest.mark.anyio
async def test_initialize_orphan_cleanup_failure_is_swallowed(logger):
    """A failing orphan cleanup must not raise out of initialize()."""
    backend = FakeBackend(logger)
    backend.cleanup_orphaned_containers = mock.AsyncMock(
        side_effect=RuntimeError("boom")
    )
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.initialize()  # should not raise
    try:
        assert runtime._backend is backend
    finally:
        await runtime.stop_background_reaper()


# ── _get_or_create_session: create vs reuse ─────────────────────────────


@pytest.mark.anyio
async def test_create_session_creates_new(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        info = await runtime.create_session(_make_spec("alpha"), action_context=_CTX)

    assert backend.started_sessions == 1
    assert info["session_id"] == "alpha"
    assert info["backend_session_id"] == "fake-1"
    assert len(runtime._sessions) == 1


@pytest.mark.anyio
async def test_create_session_reuses_existing(logger):
    """Same session_id + compatible spec reuses a fresh session."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        first = await runtime.create_session(_make_spec("beta"), action_context=_CTX)
        second = await runtime.create_session(_make_spec("beta"), action_context=_CTX)

    assert backend.started_sessions == 1  # not started again
    assert first["backend_session_id"] == second["backend_session_id"] == "fake-1"
    backend.is_session_alive.assert_not_awaited()
    assert runtime._session_leases == {}


@pytest.mark.anyio
async def test_create_session_rechecks_liveness_after_freshness_expires(logger):
    """A reused session is probed again after the freshness window."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("beta"), action_context=_CTX)
        runtime._sessions["beta"].liveness_checked_at -= 6
        await runtime.create_session(_make_spec("beta"), action_context=_CTX)

    backend.is_session_alive.assert_awaited_once()


@pytest.mark.anyio
async def test_reuse_recreates_when_backend_session_dead(logger):
    """If backend reports the session is dead, it is dropped and recreated."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        first = await runtime.create_session(_make_spec("gamma"), action_context=_CTX)
        backend._alive = False
        runtime._sessions["gamma"].liveness_checked_at -= 6
        second = await runtime.create_session(_make_spec("gamma"), action_context=_CTX)

    assert first["backend_session_id"] == "fake-1"
    assert second["backend_session_id"] == "fake-2"
    assert backend.started_sessions == 2
    assert backend.stopped_sessions == 1


# ── Backend environment compatibility on reuse ───────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize(
    "field,changed",
    [
        ("image", "other/image:latest"),
        ("cpus", 2.0),
        ("pids_limit", 64),
        ("workspace_quota_mb", 50),
        ("persistent", True),
    ],
)
async def test_incompatible_reuse_raises_conflict(logger, field, changed):
    """Reusing an ID with a different immutable environment raises a conflict."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("delta"), action_context=_CTX)
        with pytest.raises(BoxSessionConflictError) as exc_info:
            await runtime.create_session(
                _make_spec("delta", **{field: changed}), action_context=_CTX
            )

    assert field in str(exc_info.value)
    # Conflict means we did not start a second backend session.
    assert backend.started_sessions == 1


@pytest.mark.anyio
async def test_compatible_reuse_does_not_raise(logger):
    """Differing-but-non-compat field (e.g. cmd/timeout) still reuses."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(
            _make_spec("eps", cmd="echo a", timeout_sec=10), action_context=_CTX
        )
        info = await runtime.create_session(
            _make_spec("eps", cmd="echo b", timeout_sec=99),
            action_context=_CTX,
        )
    assert info["backend_session_id"] == "fake-1"
    assert backend.started_sessions == 1


# ── execute flow ────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_execute_empty_cmd_raises(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        with pytest.raises(BoxValidationError):
            await runtime.execute(_make_spec("z", cmd=""), action_context=_CTX)


@pytest.mark.anyio
async def test_execute_creates_session_and_runs(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        result = await runtime.execute(
            _make_spec("run1", cmd="echo hi"), action_context=_CTX
        )

    assert isinstance(result, BoxExecutionResult)
    assert result.status == BoxExecutionStatus.COMPLETED
    assert result.exit_code == 0
    assert result.stdout == "hello"
    assert backend.started_sessions == 1
    assert backend.exec_calls == [("fake-1", "echo hi")]
    assert len(runtime._sessions) == 1


@pytest.fixture
def box_timings(monkeypatch):
    rows = []
    monkeypatch.setattr(perf, "_directory", "memory-only")
    monkeypatch.setattr(perf, "_every", 1)
    monkeypatch.setattr(perf, "_submit", rows.append)
    with log_scope("private-trace"):
        yield rows


@pytest.mark.anyio
@pytest.mark.parametrize(
    "status,exit_code,outcome",
    [
        (BoxExecutionStatus.COMPLETED, 0, "ok"),
        (BoxExecutionStatus.COMPLETED, 1, "error"),
        (BoxExecutionStatus.TIMED_OUT, None, "timeout"),
    ],
)
async def test_execution_timings_exclude_payloads(
    logger, status, exit_code, outcome, box_timings
):
    backend = FakeBackend(logger)
    backend.exec_status = status
    backend.exec_exit_code = exit_code
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
    with perf.span("box.execute"):
        result = await runtime.execute(
            _make_spec("private-session", cmd="private command"), action_context=_CTX
        )
    assert result.status == status
    assert [r["name"] for r in box_timings] == [
        "box.session",
        "box.lock_wait",
        "box.backend",
        "box.execute",
    ]
    parent = box_timings[-1]
    assert all(r["parent_span_id"] == parent["span_id"] for r in box_timings[:-1])
    assert box_timings[2]["outcome"] == outcome
    assert "private" not in json.dumps(box_timings)


@pytest.mark.anyio
async def test_execute_updates_last_used_at(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("run2"), action_context=_CTX)
        before = runtime._sessions["run2"].info.last_used_at
        await runtime.execute(_make_spec("run2", cmd="echo hi"), action_context=_CTX)
        after = runtime._sessions["run2"].info.last_used_at
    assert after >= before


@pytest.mark.anyio
async def test_execute_timeout_drops_session(logger):
    """A TIMED_OUT result triggers the session to be dropped & backend stopped."""
    backend = FakeBackend(logger)
    backend.exec_status = BoxExecutionStatus.TIMED_OUT
    backend.exec_exit_code = None
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        result = await runtime.execute(
            _make_spec("to", cmd="sleep 999"), action_context=_CTX
        )

    assert result.status == BoxExecutionStatus.TIMED_OUT
    assert "to" not in runtime._sessions
    backend.stop_session.assert_awaited_once()


@pytest.mark.anyio
async def test_execute_error_forces_next_liveness_probe(logger):
    """A backend error invalidates the freshness shortcut."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("failed-exec"), action_context=_CTX)
        session = runtime._sessions["failed-exec"]
        backend.exec = mock.AsyncMock(side_effect=BoxError("backend unavailable"))
        with pytest.raises(BoxError, match="backend unavailable"):
            await runtime.execute(_make_spec("failed-exec"), action_context=_CTX)

    assert session.liveness_checked_at is None


# ── session expiry / reaping ────────────────────────────────────────────


@pytest.mark.anyio
async def test_reap_expired_sessions(logger):
    """Sessions idle past TTL are reaped on the next create/exec under lock."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=60)
        await runtime.create_session(_make_spec("old"), action_context=_CTX)
        # Force the session to look stale.
        stale = dt.datetime.now(_UTC) - dt.timedelta(seconds=120)
        runtime._sessions["old"].info.last_used_at = stale

        # Touching another session triggers reaping of expired ones.
        await runtime.create_session(_make_spec("fresh"), action_context=_CTX)
        await _wait_until(lambda: backend.stop_session.await_count == 1)

    assert "old" not in runtime._sessions
    assert "fresh" in runtime._sessions
    backend.stop_session.assert_awaited_once()


@pytest.mark.anyio
async def test_reap_skips_persistent_sessions(logger):
    """Persistent sessions are never reaped even when idle."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=60)
        await runtime.create_session(
            _make_spec("keep", persistent=True), action_context=_CTX
        )
        runtime._sessions["keep"].info.last_used_at = dt.datetime.now(
            _UTC
        ) - dt.timedelta(seconds=999)
        async with runtime._lock:
            await runtime._reap_expired_sessions_locked()

    assert "keep" in runtime._sessions
    backend.stop_session.assert_not_awaited()


@pytest.mark.anyio
async def test_persistent_cloud_sessions_do_not_trigger_global_reaper_scan(
    logger,
):
    """Creating another persistent session must not scan all tenants."""

    class NoGlobalIterationDict(dict):
        def __iter__(self):
            raise AssertionError("Persistent Box sessions were globally scanned")

        def items(self):
            raise AssertionError("Persistent Box sessions were globally scanned")

        def values(self):
            raise AssertionError("Persistent Box sessions were globally scanned")

    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(
            logger,
            backends=[backend],
            session_ttl_sec=60,
        )
        await runtime.create_session(
            _make_spec("first", persistent=True), action_context=_CTX
        )
        runtime._registry.live = NoGlobalIterationDict(runtime._sessions)

        second = await runtime.create_session(
            _make_spec("second", persistent=True), action_context=_CTX
        )
        async with runtime._lock:
            cleanup_tasks = await runtime._reap_expired_sessions_locked()
        status = await runtime.get_status()

    assert second["session_id"] == "second"
    assert cleanup_tasks == []
    assert status["active_sessions"] == 2
    assert status["managed_processes"] == 0
    assert runtime._expirable_session_ids == set()


@pytest.mark.anyio
async def test_reap_disabled_when_ttl_non_positive(logger):
    """ttl <= 0 disables reaping entirely."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0)
        await runtime.create_session(_make_spec("immortal"), action_context=_CTX)
        runtime._sessions["immortal"].info.last_used_at = dt.datetime.now(
            _UTC
        ) - dt.timedelta(days=7)
        async with runtime._lock:
            await runtime._reap_expired_sessions_locked()

    assert "immortal" in runtime._sessions
    backend.stop_session.assert_not_awaited()


@pytest.mark.anyio
async def test_background_reaper_drops_idle_session_without_new_request(logger):
    """The background reaper cleans idle sessions without another RPC call."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0.05)
        await runtime.initialize()

    try:
        await runtime.create_session(_make_spec("idle"), action_context=_CTX)
        runtime._sessions["idle"].info.last_used_at = dt.datetime.now(
            _UTC
        ) - dt.timedelta(seconds=1)

        await _wait_until(
            lambda: (
                "idle" not in runtime._sessions
                and backend.stop_session.await_count == 1
            )
        )

        backend.stop_session.assert_awaited_once()
    finally:
        await runtime.stop_background_reaper()


@pytest.mark.anyio
async def test_slow_reaper_cleanup_only_blocks_same_session_id(logger):
    """Slow backend cleanup should not hold the global runtime lock."""
    backend = FakeBackend(logger)
    stop_started = asyncio.Event()
    release_stop = asyncio.Event()

    async def slow_stop_session(session: BoxSessionInfo):
        stop_started.set()
        await release_stop.wait()
        backend.stopped_sessions += 1

    backend.stop_session = mock.AsyncMock(side_effect=slow_stop_session)

    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0.05)
        runtime.start_background_reaper()

    same_id_task: asyncio.Task[dict] | None = None
    try:
        await runtime.create_session(_make_spec("slow"), action_context=_CTX)
        runtime._sessions["slow"].info.last_used_at = dt.datetime.now(
            _UTC
        ) - dt.timedelta(seconds=1)

        await asyncio.wait_for(stop_started.wait(), timeout=1)
        assert "slow" not in runtime._sessions
        assert "slow" in runtime._closing_session_tasks

        fresh = await asyncio.wait_for(
            runtime.create_session(
                _make_spec("fresh", persistent=True), action_context=_CTX
            ),
            timeout=0.2,
        )
        assert fresh["session_id"] == "fresh"

        same_id_task = asyncio.create_task(
            runtime.create_session(_make_spec("slow"), action_context=_CTX)
        )
        await asyncio.sleep(0.05)
        assert not same_id_task.done()

        release_stop.set()
        recreated = await asyncio.wait_for(same_id_task, timeout=1)

        assert recreated["session_id"] == "slow"
        assert recreated["backend_session_id"] == "fake-3"
        assert "slow" not in runtime._closing_session_tasks
        backend.stop_session.assert_awaited_once()
    finally:
        release_stop.set()
        if same_id_task is not None and not same_id_task.done():
            same_id_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await same_id_task
        await runtime.stop_background_reaper()


@pytest.mark.anyio
async def test_background_reaper_skips_active_execute(logger):
    """An in-flight execute() protects its session from TTL cleanup."""
    backend = FakeBackend(logger)
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_exec(
        session: BoxSessionInfo, spec: BoxSpec
    ) -> BoxExecutionResult:
        backend.exec_calls.append((session.backend_session_id, spec.cmd))
        started.set()
        await release.wait()
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=backend.name,
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout="done",
            stderr="",
            duration_ms=100,
        )

    backend.exec = blocking_exec

    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0.05)
        runtime.start_background_reaper()

    task = asyncio.create_task(
        runtime.execute(_make_spec("busy", cmd="sleep"), action_context=_CTX)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        async with runtime._lock:
            runtime._sessions["busy"].info.last_used_at = dt.datetime.now(
                _UTC
            ) - dt.timedelta(seconds=1)
            assert runtime._active_exec_counts["busy"] == 1

        await asyncio.sleep(0.15)

        assert "busy" in runtime._sessions
        backend.stop_session.assert_not_awaited()

        release.set()
        result = await task
        assert result.status == BoxExecutionStatus.COMPLETED
        assert not runtime._active_exec_counts
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await runtime.stop_background_reaper()


@pytest.mark.anyio
async def test_execute_cancel_clears_active_counter(logger):
    """execute() must release active counters even on asyncio cancellation."""
    backend = FakeBackend(logger)
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_exec(
        session: BoxSessionInfo, spec: BoxSpec
    ) -> BoxExecutionResult:
        started.set()
        await release.wait()
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=backend.name,
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout="",
            stderr="",
            duration_ms=0,
        )

    backend.exec = blocking_exec

    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])

    task = asyncio.create_task(
        runtime.execute(_make_spec("cancel", cmd="sleep"), action_context=_CTX)
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    assert runtime._active_exec_counts["cancel"] == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not runtime._active_exec_counts
    assert "cancel" not in runtime._sessions
    backend.stop_session.assert_awaited_once()


@pytest.mark.anyio
async def test_cancelling_queued_execute_preserves_running_session(logger, box_timings):
    backend = FakeBackend(logger)
    started = asyncio.Event()
    release = asyncio.Event()
    original_exec = backend.exec

    async def blocking_exec(session, spec):
        started.set()
        await release.wait()
        return await original_exec(session, spec)

    backend.exec = blocking_exec
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
    running = asyncio.create_task(
        runtime.execute(_make_spec("shared"), action_context=_CTX)
    )
    await started.wait()
    old_session = runtime._sessions["shared"]
    queued = asyncio.create_task(
        runtime.execute(_make_spec("shared"), action_context=_CTX)
    )
    await _wait_until(lambda: runtime._active_exec_counts["shared"] == 2)

    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    assert box_timings[-1]["name"] == "box.lock_wait"
    assert box_timings[-1]["outcome"] == "cancelled"
    assert runtime._sessions["shared"] is old_session
    assert not old_session.closing
    assert runtime._active_exec_counts["shared"] == 1
    backend.stop_session.assert_not_awaited()

    release.set()
    assert (await running).ok
    assert backend.exec_calls == [("fake-1", "echo hi")]


@pytest.mark.anyio
@pytest.mark.parametrize("interrupt", ["cancel", "timeout"])
async def test_interrupted_execute_fences_queued_work_before_unlock(logger, interrupt):
    backend = FakeBackend(logger)
    started = asyncio.Event()
    release = asyncio.Event()
    entered_commands = []
    original_exec = backend.exec

    async def blocking_exec(session, spec):
        entered_commands.append(spec.cmd)
        if spec.cmd == "blocked":
            started.set()
            await release.wait()
            result = await original_exec(session, spec)
            return result.model_copy(update={"status": BoxExecutionStatus.TIMED_OUT})
        return await original_exec(session, spec)

    backend.exec = blocking_exec
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
    other = await runtime.create_session(_make_spec("other"), action_context=_CTX)
    running = asyncio.create_task(
        runtime.execute(_make_spec("shared", cmd="blocked"), action_context=_CTX)
    )
    await started.wait()
    old_session = runtime._sessions["shared"]
    queued = asyncio.create_task(
        runtime.execute(_make_spec("shared", cmd="queued"), action_context=_CTX)
    )
    await _wait_until(lambda: runtime._active_exec_counts["shared"] == 2)

    # Hold the global lock so retirement cannot hide a missing execution fence.
    async with runtime._lock:
        if interrupt == "cancel":
            running.cancel()
        else:
            release.set()
        await asyncio.wait_for(old_session.lock.acquire(), timeout=1)
        old_session.lock.release()
        assert old_session.closing
        assert entered_commands == ["blocked"]

    with pytest.raises(BoxSessionNotFoundError):
        await queued
    if interrupt == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await running
    else:
        assert (await running).status == BoxExecutionStatus.TIMED_OUT
    assert "shared" not in runtime._sessions
    backend.stop_session.assert_awaited_once_with(old_session.info)
    assert (
        runtime._sessions["other"].info.backend_session_id
        == other["backend_session_id"]
    )

    assert (
        await runtime.execute(_make_spec("shared", cmd="fresh"), action_context=_CTX)
    ).ok
    assert (
        runtime._sessions["shared"].info.backend_session_id
        != old_session.info.backend_session_id
    )
    assert entered_commands == ["blocked", "fresh"]


@pytest.mark.anyio
@pytest.mark.parametrize("retry", ["acquire", "delete"])
async def test_failed_cleanup_retains_fence_and_can_be_retried(logger, retry):
    backend = FakeBackend(logger)
    backend.stop_session.side_effect = RuntimeError("cannot stop container")
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], max_sessions=1)
    await runtime.create_session(_make_spec("failed"), action_context=_CTX)
    old_session = runtime._sessions["failed"]

    with pytest.raises(BoxError, match="cannot stop container"):
        await runtime.delete_session("failed")
    assert runtime._sessions["failed"] is old_session
    assert old_session.closing
    assert not runtime._closing_session_tasks
    with pytest.raises(BoxCapacityExceededError):
        await runtime.create_session(_make_spec("other"), action_context=_CTX)
    with pytest.raises(BoxError, match="cannot stop container"):
        await asyncio.wait_for(
            runtime.create_session(_make_spec("failed"), action_context=_CTX), timeout=1
        )
    assert backend.started_sessions == 1
    assert backend.exec_calls == []

    backend.stop_session.side_effect = backend._stop_session
    if retry == "delete":
        await runtime.delete_session("failed")
    fresh = await runtime.create_session(_make_spec("failed"), action_context=_CTX)
    assert fresh["backend_session_id"] != old_session.info.backend_session_id
    assert not runtime._sessions["failed"].closing


@pytest.mark.anyio
async def test_cancelled_execute_keeps_cancellation_when_cleanup_fails(logger):
    backend = FakeBackend(logger)
    started = asyncio.Event()

    async def blocking_exec(session, spec):
        started.set()
        await asyncio.Event().wait()

    backend.exec = blocking_exec
    backend.stop_session.side_effect = RuntimeError("cannot stop container")
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
    running = asyncio.create_task(
        runtime.execute(_make_spec("failed"), action_context=_CTX)
    )
    await started.wait()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert runtime._sessions["failed"].closing
    assert not runtime._active_exec_counts
    backend.stop_session.assert_awaited_once()


@pytest.mark.anyio
async def test_managed_process_cleanup_failure_still_stops_backend(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
    await runtime.create_session(_make_spec("managed"), action_context=_CTX)
    await runtime.start_managed_process(
        "managed", BoxManagedProcessSpec(command="daemon")
    )
    with mock.patch.object(
        runtime,
        "_terminate_managed_process",
        side_effect=RuntimeError("terminate failed"),
    ):
        with pytest.raises(BoxError, match="Failed to terminate managed processes"):
            await runtime.delete_session("managed")
    backend.stop_session.assert_awaited_once()
    assert runtime._sessions["managed"].closing
    assert "default" in runtime._sessions["managed"].managed_processes
    await runtime.delete_session("managed")
    assert "managed" not in runtime._sessions


@pytest.mark.anyio
async def test_background_reaper_skips_running_managed_process(logger):
    """An idle session with a running managed process is not TTL-reaped."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0.05)
        runtime.start_background_reaper()

    try:
        await runtime.create_session(_make_spec("managed"), action_context=_CTX)
        await runtime.start_managed_process(
            "managed", BoxManagedProcessSpec(command="daemon")
        )
        await _settle()
        runtime._sessions["managed"].info.last_used_at = dt.datetime.now(
            _UTC
        ) - dt.timedelta(seconds=1)

        await asyncio.sleep(0.15)

        assert "managed" in runtime._sessions
        backend.stop_session.assert_not_awaited()

        await runtime.stop_managed_process("managed", "default")
        if "managed" in runtime._sessions:
            runtime._sessions["managed"].info.last_used_at = dt.datetime.now(
                _UTC
            ) - dt.timedelta(seconds=1)

        await _wait_until(
            lambda: (
                "managed" not in runtime._sessions
                and backend.stop_session.await_count == 1
            )
        )
        backend.stop_session.assert_awaited_once()
    finally:
        if "managed" in runtime._sessions:
            managed_process = runtime._sessions["managed"].managed_processes.get(
                "default"
            )
            if managed_process is not None and managed_process.is_running:
                await runtime.stop_managed_process("managed", "default")
        await runtime.stop_background_reaper()


# ── delete_session / shutdown ───────────────────────────────────────────


@pytest.mark.anyio
async def test_delete_unknown_session_raises(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        with pytest.raises(BoxSessionNotFoundError):
            await runtime.delete_session("nope")


@pytest.mark.anyio
async def test_delete_session_stops_backend(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("del"), action_context=_CTX)
        await runtime.delete_session("del")

    assert "del" not in runtime._sessions
    backend.stop_session.assert_awaited_once()


@pytest.mark.anyio
async def test_shutdown_drops_all_sessions_including_persistent(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("ephemeral"), action_context=_CTX)
        await runtime.create_session(
            _make_spec("persist", persistent=True), action_context=_CTX
        )
        await runtime.shutdown()

    assert "ephemeral" not in runtime._sessions
    assert "persist" not in runtime._sessions
    assert backend.stopped_sessions == 2


@pytest.mark.anyio
async def test_stop_reaper_during_wakeup(logger, monkeypatch):
    runtime = BoxRuntime(logger, backends=[FakeBackend(logger)], session_ttl_sec=60)
    waiting = asyncio.Event()
    wait = runtime._reaper_wakeup.wait

    async def observe_wait():
        waiting.set()
        return await wait()

    monkeypatch.setattr(runtime._reaper_wakeup, "wait", observe_wait)
    runtime.start_background_reaper()
    reaper = runtime._reaper_task
    assert reaper is not None
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        # Queue the wakeup and stop in the same loop turn. The inner wait
        # can complete before wait_for observes cancellation of the reaper.
        runtime.start_background_reaper()
        stop = asyncio.create_task(runtime.stop_background_reaper())
        done, _ = await asyncio.wait({stop}, timeout=2)
        assert stop in done
        await stop
        assert reaper.done()
    finally:
        if not reaper.done():
            reaper.cancel()
            await asyncio.gather(reaper, return_exceptions=True)


@pytest.mark.anyio
async def test_shutdown_does_not_stop_background_reaper(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0.05)
        await runtime.initialize()

    try:
        reaper_task = runtime._reaper_task
        assert reaper_task is not None

        await runtime.create_session(_make_spec("before-shutdown"), action_context=_CTX)
        await runtime.shutdown()

        assert runtime._reaper_task is reaper_task
        assert not reaper_task.done()

        await runtime.create_session(_make_spec("after-shutdown"), action_context=_CTX)
        runtime._sessions["after-shutdown"].info.last_used_at = dt.datetime.now(
            _UTC
        ) - dt.timedelta(seconds=1)

        await _wait_until(
            lambda: (
                "after-shutdown" not in runtime._sessions
                and backend.stopped_sessions == 2
            )
        )
        assert backend.stopped_sessions == 2
    finally:
        await runtime.stop_background_reaper()


# ── get_status / get_backend_info / get_session(s) ──────────────────────


@pytest.mark.anyio
async def test_get_status_reports_sessions_and_ttl(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=42)
        await runtime.create_session(_make_spec("a"), action_context=_CTX)
        await runtime.create_session(_make_spec("b"), action_context=_CTX)
        status = await runtime.get_status()

    assert status["active_sessions"] == 2
    assert status["session_ttl_sec"] == 42
    assert status["managed_processes"] == 0
    assert status["backend"] == {"name": "fake", "available": True}


@pytest.mark.anyio
async def test_optional_backend_routes_each_probe_without_local_fallback(
    logger, monkeypatch
):
    class RoutedBackend(FakeBackend):
        name = "routed"
        explicit_only = True
        scoped = True
        resource_limits = {"memory_mb": True}

        def for_workspace(self, workspace_uuid):
            return alternate if workspace_uuid == "other" else self

        def capabilities(self):
            return {"network_off": self is alternate}

    monkeypatch.setattr(
        "langbot_plugin.box.provider_registry.OPTIONAL_BACKENDS", (RoutedBackend,)
    )
    primary = RoutedBackend(logger, name="routed")
    alternate = RoutedBackend(logger, name="routed")
    local = FakeBackend(logger, name="docker")
    runtime = BoxRuntime(logger, backends=[primary, local])
    assert await runtime._select_backend() is local
    assert await runtime.get_backend_info() == {"name": "docker", "available": True}
    for workspace in ("other", "default", "other"):
        rows = await runtime.get_backends(workspace_uuid=workspace)
        row = next(r for r in rows if r["name"] == "routed")
        assert row["available"] and row["limit_capabilities"]["memory_mb"]
        assert row["capabilities"] == {"network_off": workspace == "other"}


@pytest.mark.anyio
async def test_volume_lifecycle_rejects_foreign_storage_and_stops_before_reset(
    logger, monkeypatch
):
    class TestVolume(LocalWorkspace):
        pass

    class RemoteBackend(FakeBackend, VolumeSandboxBackend[TestVolume]):
        volume_type = TestVolume

        async def start_volume_session(self, spec, volume, max_entries):
            assert (
                spec.host_path is None and max_entries == runtime.max_workspace_entries
            )
            events.append("start")
            info = await super().start_session(spec)
            info.durable_workspace = spec.durable_workspace
            return info

        async def delete_volume(self, volume, run_blocking):
            self.stop_session.assert_awaited_once()
            events.append("reset")

    events = []
    backend = RemoteBackend(logger, name="remote")
    runtime = BoxRuntime(logger, backends=[backend])
    spec = _make_spec("project", durable_workspace="assistant")
    with pytest.raises(BoxValidationError, match="storage provider"):
        await runtime.create_session(spec, action_context=_CTX)
    with pytest.raises(BoxValidationError, match="storage provider"):
        await runtime.delete_durable_workspace(spec, _CTX)
    assert not events
    monkeypatch.setattr(runtime, "_storage", TestVolume)
    await runtime.create_session(spec, action_context=_CTX)
    assert not await runtime.delete_durable_workspace(spec, _CTX, only_if_asleep=True)
    assert await runtime.delete_durable_workspace(spec, _CTX)
    assert events == ["start", "reset"]


@pytest.mark.anyio
async def test_get_backend_info_unavailable(logger):
    """is_available raising → reported as unavailable."""
    backend = FakeBackend(logger)
    backend.is_available = mock.AsyncMock(side_effect=RuntimeError("probe failed"))
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        runtime._backend = backend
        info = await runtime.get_backend_info()
    assert info == {"name": "fake", "available": False}


@pytest.mark.anyio
async def test_get_backend_info_none_when_no_backend(logger):
    """All backends unavailable → backend info reports name None / not available."""
    backend = FakeBackend(logger, available=False)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        info = await runtime.get_backend_info()
    assert info == {"name": None, "available": False}


@pytest.mark.anyio
async def test_get_sessions_and_get_session(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("one"), action_context=_CTX)
        sessions = runtime.get_sessions()
        single = runtime.get_session("one")

    assert len(sessions) == 1
    assert single["session_id"] == "one"
    assert "managed_processes" not in single  # none started


@pytest.mark.anyio
async def test_workspace_session_index_avoids_global_scan_and_cleans_up(logger):
    class NoGlobalIterationDict(dict):
        def __iter__(self):
            raise AssertionError("Workspace lookup scanned every Box session")

        def values(self):
            raise AssertionError("Workspace lookup scanned every Box session")

    backend = FakeBackend(logger)
    workspace_a = ActionContext(
        instance_uuid="instance",
        workspace_uuid="workspace-a",
        placement_generation=1,
    )
    workspace_b = workspace_a.model_copy(update={"workspace_uuid": "workspace-b"})
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(
            _make_spec("session-a"),
            action_context=workspace_a,
        )
        await runtime.create_session(
            _make_spec("session-b"),
            action_context=workspace_b,
        )
        runtime._registry.live = NoGlobalIterationDict(runtime._sessions)

        sessions_a = runtime.get_sessions_for_workspace(workspace_a)
        assert [session["session_id"] for session in sessions_a] == ["session-a"]

        await runtime.delete_session("session-a")
        assert runtime.get_sessions_for_workspace(workspace_a) == []
        assert ("instance", "workspace-a") not in runtime._session_ids_by_workspace

        await runtime.delete_session("session-b")
        assert runtime._session_ids_by_workspace == {}


def test_get_session_unknown_raises(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        with pytest.raises(BoxSessionNotFoundError):
            runtime.get_session("ghost")


# ── _get_backend / backend selection ────────────────────────────────────


@pytest.mark.anyio
async def test_get_backend_selects_first_available(logger):
    unavailable = FakeBackend(logger, name="fake", available=False)
    available = FakeBackend(logger, name="other", available=True)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[unavailable, available])
        selected = await runtime._get_backend()
    assert selected is available


@pytest.mark.anyio
async def test_get_backend_raises_when_none_available(logger):
    backend = FakeBackend(logger, available=False)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        with pytest.raises(BoxBackendUnavailableError):
            await runtime._get_backend()


@pytest.mark.anyio
async def test_get_backend_caches_selection(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        first = await runtime._get_backend()
        second = await runtime._get_backend()
    assert first is second is backend
    # initialize() only runs during the first selection.
    assert backend.initialize_calls == 1


@pytest.mark.anyio
async def test_select_backend_forced_local_picks_local_name(logger):
    """box.backend=local fans out to local container backends."""
    nsjail = FakeBackend(logger, name="nsjail", available=True)
    e2b = FakeBackend(logger, name="e2b", available=True)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[e2b, nsjail])
        runtime.init({"backend": "local"})
        selected = await runtime._select_backend()
    assert selected is nsjail


@pytest.mark.anyio
async def test_select_backend_forced_local_no_local_returns_none(logger):
    e2b = FakeBackend(logger, name="e2b", available=True)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[e2b])
        runtime.init({"backend": "local"})
        selected = await runtime._select_backend()
    assert selected is None


@pytest.mark.anyio
async def test_select_backend_probe_exception_skips_backend(logger):
    """A backend whose probe raises is skipped in favour of the next one."""
    bad = FakeBackend(logger, name="bad", available=True)
    bad.is_available = mock.AsyncMock(side_effect=RuntimeError("probe blew up"))
    good = FakeBackend(logger, name="good", available=True)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[bad, good])
        selected = await runtime._select_backend()
    assert selected is good


# ── managed processes ───────────────────────────────────────────────────


async def _settle():
    """Yield control so background tasks (drain/watch) get a chance to run."""
    await asyncio.sleep(0)
    await asyncio.sleep(0)


@pytest.mark.anyio
async def test_start_managed_process_creates_and_reports_running(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("mp"), action_context=_CTX)
        info = await runtime.start_managed_process(
            "mp", BoxManagedProcessSpec(command="sleep", args=["1"])
        )
        await _settle()

        assert info["session_id"] == "mp"
        assert info["process_id"] == "default"
        assert info["status"] == BoxManagedProcessStatus.RUNNING.value

        # get_managed_process returns the same view.
        got = runtime.get_managed_process("mp", "default")
        assert got["command"] == "sleep"
        assert got["args"] == ["1"]

        # get_session surfaces the managed process.
        session = runtime.get_session("mp")
        assert "managed_processes" in session
        assert "managed_process" in session  # 'default' alias
        assert session["managed_process"]["status"] == (
            BoxManagedProcessStatus.RUNNING.value
        )

        # get_status counts the running managed process.
        status = await runtime.get_status()
        assert status["managed_processes"] == 1

        # Clean up: stop the process and its background tasks.
        await runtime.stop_managed_process("mp", "default")


@pytest.mark.anyio
async def test_start_managed_process_unknown_session_raises(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        with pytest.raises(BoxSessionNotFoundError):
            await runtime.start_managed_process(
                "ghost", BoxManagedProcessSpec(command="sleep")
            )


@pytest.mark.anyio
async def test_start_managed_process_replaces_running_one(logger):
    """Starting a process when one is already running terminates the old one."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("mp2"), action_context=_CTX)
        await runtime.start_managed_process(
            "mp2", BoxManagedProcessSpec(command="first")
        )
        await _settle()
        first_proc = backend.last_process

        await runtime.start_managed_process(
            "mp2", BoxManagedProcessSpec(command="second")
        )
        await _settle()

        # The stale process was terminated before the new one started.
        assert first_proc.returncode is not None
        got = runtime.get_managed_process("mp2", "default")
        assert got["command"] == "second"

        await runtime.stop_managed_process("mp2", "default")


@pytest.mark.anyio
async def test_get_managed_process_not_found_raises(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("mp3"), action_context=_CTX)
        with pytest.raises(BoxManagedProcessNotFoundError):
            runtime.get_managed_process("mp3", "default")


def test_get_managed_process_unknown_session_raises(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        with pytest.raises(BoxSessionNotFoundError):
            runtime.get_managed_process("ghost", "default")


@pytest.mark.anyio
async def test_stop_managed_process_terminates_and_marks_exited(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("mp4"), action_context=_CTX)
        await runtime.start_managed_process(
            "mp4", BoxManagedProcessSpec(command="daemon")
        )
        await _settle()
        proc = backend.last_process

        await runtime.stop_managed_process("mp4", "default")

        assert proc.returncode is not None
        # The process entry was removed from the session.
        with pytest.raises(BoxManagedProcessNotFoundError):
            runtime.get_managed_process("mp4", "default")


@pytest.mark.anyio
async def test_stop_managed_process_unknown_raises(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("mp5"), action_context=_CTX)
        with pytest.raises(BoxManagedProcessNotFoundError):
            await runtime.stop_managed_process("mp5", "default")


@pytest.mark.anyio
async def test_stop_managed_process_unknown_session_raises(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        with pytest.raises(BoxSessionNotFoundError):
            await runtime.stop_managed_process("ghost", "default")


@pytest.mark.anyio
async def test_watch_managed_process_marks_exit_on_natural_finish(logger):
    """When the underlying process exits, the watcher records the exit code."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("mp6"), action_context=_CTX)
        await runtime.start_managed_process(
            "mp6", BoxManagedProcessSpec(command="quickexit")
        )
        await _settle()

        proc = backend.last_process
        proc.finish(code=3)
        await _settle()

        got = runtime.get_managed_process("mp6", "default")
        assert got["status"] == BoxManagedProcessStatus.EXITED.value
        assert got["exit_code"] == 3


@pytest.mark.anyio
async def test_reap_skips_session_with_running_managed_process(logger):
    """An idle session is NOT reaped while it has a running managed process."""
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=60)
        await runtime.create_session(_make_spec("mp7"), action_context=_CTX)
        await runtime.start_managed_process(
            "mp7", BoxManagedProcessSpec(command="daemon")
        )
        await _settle()
        runtime._sessions["mp7"].info.last_used_at = dt.datetime.now(
            _UTC
        ) - dt.timedelta(seconds=999)

        async with runtime._lock:
            await runtime._reap_expired_sessions_locked()

        assert "mp7" in runtime._sessions  # protected by running process
        await runtime.stop_managed_process("mp7", "default")


@pytest.mark.anyio
async def test_session_memory_change_is_a_conflict(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(
            _make_spec("memory", memory_mb=256), action_context=_CTX
        )
        with pytest.raises(BoxSessionConflictError, match="memory_mb=256"):
            await runtime.create_session(
                _make_spec("memory", memory_mb=512), action_context=_CTX
            )
        await runtime.shutdown()


def test_runtime_workspace_root_uses_data_dir_not_legacy_local_config(logger, tmp_path):
    config = {
        "local": {
            "host_root": "./data/box",
            "default_workspace": "",
            "allowed_mount_roots": ["./data/box", "/tmp"],
        }
    }
    with mock.patch("os.getenv", return_value=json.dumps(config)):
        runtime = BoxRuntime(
            logger, backends=[FakeBackend(logger)], data_dir=tmp_path / "box-data"
        )

    assert runtime._runtime_workspace_root() == str(
        (tmp_path / "box-data" / "workspaces").resolve()
    )
    assert not (tmp_path / "data/box/default").exists()


@pytest.mark.anyio
async def test_session_capacity_is_enforced(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], max_sessions=1)
        await runtime.create_session(_make_spec("one"), action_context=_CTX)
        with pytest.raises(BoxCapacityExceededError, match="capacity"):
            await runtime.create_session(_make_spec("two"), action_context=_CTX)
        await runtime.shutdown()


@pytest.mark.anyio
async def test_closing_session_still_counts_toward_capacity(logger):
    backend = FakeBackend(logger)
    stop_started = asyncio.Event()
    release_stop = asyncio.Event()

    async def slow_stop_session(session: BoxSessionInfo):
        stop_started.set()
        await release_stop.wait()

    backend.stop_session = mock.AsyncMock(side_effect=slow_stop_session)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], max_sessions=1)
        await runtime.create_session(_make_spec("one"), action_context=_CTX)
        delete_task = asyncio.create_task(runtime.delete_session("one"))
        await stop_started.wait()

        with pytest.raises(BoxCapacityExceededError, match="capacity"):
            await runtime.create_session(_make_spec("two"), action_context=_CTX)

        release_stop.set()
        await delete_task
        created = await runtime.create_session(_make_spec("two"), action_context=_CTX)
        assert created["session_id"] == "two"
        await runtime.shutdown()


@pytest.mark.anyio
async def test_different_sessions_start_without_global_io_lock(logger):
    backend = FakeBackend(logger)
    original_start = backend.start_session
    both_entered = asyncio.Event()
    release = asyncio.Event()
    entered = 0

    async def blocked_start(spec):
        nonlocal entered
        entered += 1
        if entered == 2:
            both_entered.set()
        await release.wait()
        return await original_start(spec)

    backend.start_session = mock.AsyncMock(side_effect=blocked_start)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        first = asyncio.create_task(
            runtime.create_session(_make_spec("first"), action_context=_CTX)
        )
        second = asyncio.create_task(
            runtime.create_session(_make_spec("second"), action_context=_CTX)
        )
        await asyncio.wait_for(both_entered.wait(), timeout=1)
        release.set()
        await asyncio.gather(first, second)
        await runtime.shutdown()


@pytest.mark.anyio
async def test_delete_during_managed_process_start_leaves_no_orphan(logger):
    backend = FakeBackend(logger)
    entered = asyncio.Event()
    release = asyncio.Event()
    process = FakeProcess()

    async def blocked_start(session, spec):
        entered.set()
        await release.wait()
        return process

    backend.start_managed_process = mock.AsyncMock(side_effect=blocked_start)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        await runtime.create_session(_make_spec("race"), action_context=_CTX)
        starting = asyncio.create_task(
            runtime.start_managed_process(
                "race", BoxManagedProcessSpec(command="daemon")
            )
        )
        await entered.wait()
        deleting = asyncio.create_task(runtime.delete_session("race"))
        await asyncio.sleep(0)
        release.set()
        await starting
        await deleting

    assert "race" not in runtime._sessions
    process.terminate.assert_called_once()
    backend.stop_session.assert_awaited_once()


@pytest.mark.anyio
async def test_delete_waits_for_inflight_session_creation(logger):
    backend = FakeBackend(logger)
    original_start = backend.start_session
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_start(spec):
        entered.set()
        await release.wait()
        return await original_start(spec)

    backend.start_session = mock.AsyncMock(side_effect=blocked_start)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend])
        creating = asyncio.create_task(
            runtime.create_session(_make_spec("create-race"), action_context=_CTX)
        )
        await entered.wait()
        deleting = asyncio.create_task(runtime.delete_session("create-race"))
        await asyncio.sleep(0)
        release.set()
        await creating
        await deleting

    assert "create-race" not in runtime._sessions
    backend.stop_session.assert_awaited_once()


@pytest.mark.anyio
async def test_managed_process_capacity_and_completed_retention(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(
            logger,
            backends=[backend],
            max_managed_processes=1,
            completed_process_retention_sec=0,
        )
        await runtime.create_session(_make_spec("p1"), action_context=_CTX)
        await runtime.create_session(_make_spec("p2"), action_context=_CTX)
        await runtime.start_managed_process(
            "p1", BoxManagedProcessSpec(command="daemon")
        )
        with pytest.raises(BoxCapacityExceededError, match="capacity"):
            await runtime.start_managed_process(
                "p2", BoxManagedProcessSpec(command="daemon")
            )

        backend.last_process.finish(0)
        await _wait_until(lambda: not runtime._sessions["p1"].managed_processes)
        await runtime.start_managed_process(
            "p2", BoxManagedProcessSpec(command="daemon")
        )
        await runtime.shutdown()


@pytest.mark.anyio
async def test_completed_process_diagnostics_are_globally_bounded(logger):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(
            logger,
            backends=[backend],
            max_completed_processes=1,
            completed_process_retention_sec=300,
        )
        await runtime.create_session(_make_spec("bounded"), action_context=_CTX)
        await runtime.start_managed_process(
            "bounded", BoxManagedProcessSpec(process_id="one", command="true")
        )
        first = backend.last_process
        first.finish(0)
        await _wait_until(
            lambda: runtime._sessions["bounded"].managed_processes["one"].exit_code == 0
        )

        await runtime.start_managed_process(
            "bounded", BoxManagedProcessSpec(process_id="two", command="true")
        )
        second = backend.last_process
        second.finish(0)
        await _wait_until(
            lambda: "one" not in runtime._sessions["bounded"].managed_processes
        )

        assert set(runtime._sessions["bounded"].managed_processes) == {"two"}
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_capacity_and_reuse_are_atomic_at_full_capacity(logger):
    from langbot_plugin.box.tenancy import namespace_session_id

    context = ActionContext(
        instance_uuid="instance", workspace_uuid="workspace", placement_generation=1
    )
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger=logger, backends=[backend], max_sessions=1)
    await runtime.initialize()
    try:
        spec = BoxSpec(session_id=namespace_session_id(context, "shared"))
        first, second = await asyncio.gather(
            runtime.create_session(spec, action_context=context),
            runtime.create_session(spec, action_context=context),
        )
        assert first["backend_session_id"] == second["backend_session_id"]
        assert await runtime.get_capacity(context) == {
            "limit": 1,
            "used": 1,
            "remaining": 0,
        }
        await runtime.create_session(spec, action_context=context)
        with pytest.raises(BoxCapacityExceededError):
            await runtime.create_session(
                BoxSpec(session_id=namespace_session_id(context, "another")),
                action_context=context,
            )
    finally:
        await runtime.shutdown()


@pytest.mark.anyio
async def test_fixed_mount_conflict_preserves_existing_session(logger, tmp_path):
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend], data_dir=tmp_path / "box")
    await runtime.initialize()
    descriptor, content = _make_artifact({"README.md": b"pkg"})
    await runtime.prepare_artifact(descriptor, content, _CTX)
    original = _make_spec("fixed", cmd="before")
    await runtime.execute(original, _CTX)
    changed = original.model_copy(
        update={
            "artifact_mounts": [
                BoxArtifactMountSpec(content_digest=descriptor.content_digest)
            ]
        }
    )
    with pytest.raises(BoxSessionConflictError, match="existing session was preserved"):
        await runtime.execute(changed, _CTX)
    await runtime.execute(original.model_copy(update={"cmd": "after"}), _CTX)
    assert backend.started_sessions == 1
    backend.stop_session.assert_not_awaited()
    await runtime.stop_background_reaper()
    await runtime.shutdown()


@pytest.mark.anyio
async def test_workspace_capacity_counts_inflight_creation_and_releases_slots(logger):
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0)
    context_a = ActionContext(
        instance_uuid="instance", workspace_uuid="a", placement_generation=1
    )
    context_b = ActionContext(
        instance_uuid="instance", workspace_uuid="b", placement_generation=1
    )
    entered, release = asyncio.Event(), asyncio.Event()
    original = backend.start_session

    async def start(spec):
        if spec.session_id == "a-pending":
            entered.set()
            await release.wait()
        return await original(spec)

    backend.start_session = start
    pending = asyncio.create_task(
        runtime.create_session(
            _make_spec("a-pending", workspace_max_sessions=1), action_context=context_a
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(BoxCapacityExceededError, match="Workspace"):
            await runtime.create_session(
                _make_spec("a-extra", workspace_max_sessions=1),
                action_context=context_a,
            )
        await runtime.create_session(
            _make_spec("b-independent", workspace_max_sessions=1),
            action_context=context_b,
        )
        release.set()
        await pending
        # Lower/new limits do not prevent reusing an existing Box.
        reused = await runtime.create_session(
            _make_spec("a-pending", workspace_max_sessions=1), action_context=context_a
        )
        assert reused["session_id"] == "a-pending"
        await runtime.delete_session("a-pending")
        await runtime.create_session(
            _make_spec("a-after-release", workspace_max_sessions=1),
            action_context=context_a,
        )
        assert set(runtime._sessions) == {"a-after-release", "b-independent"}
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await runtime.shutdown()
    assert runtime._workspace_reserved_sessions == {}


@pytest.mark.anyio
async def test_workspace_capacity_requires_trusted_identity(logger):
    runtime = BoxRuntime(logger, backends=[FakeBackend(logger)], session_ttl_sec=0)
    with pytest.raises(BoxValidationError, match="trusted Workspace context"):
        await runtime.create_session(_make_spec("unscoped", workspace_max_sessions=1))
    assert runtime._sessions == {}


@pytest.mark.anyio
async def test_idle_ttl_snapshot_expires_persistent_but_never_active_sessions(logger):
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0)
    await runtime.create_session(
        _make_spec("idle", persistent=True, idle_ttl_sec=2), action_context=_CTX
    )
    await runtime.create_session(
        _make_spec("active", persistent=True, idle_ttl_sec=2), action_context=_CTX
    )
    await runtime.create_session(
        _make_spec("legacy", persistent=True), action_context=_CTX
    )
    await runtime.stop_background_reaper()
    # Reuse must retain the original TTL snapshot.
    await runtime.create_session(
        _make_spec("idle", persistent=True, idle_ttl_sec=100), action_context=_CTX
    )
    for session in runtime._sessions.values():
        session.info.last_used_at -= dt.timedelta(seconds=3)
    async with runtime._lock:
        runtime._registry.claim_execution(runtime._sessions["active"])
        cleanup = await runtime._reap_expired_sessions_locked()
    await runtime._wait_for_session_cleanups(cleanup)
    assert set(runtime._sessions) == {"active", "legacy"}
    async with runtime._lock:
        active = runtime._sessions["active"]
        runtime._registry.finish_execution(active)
        active.info.last_used_at -= dt.timedelta(seconds=3)
        cleanup = await runtime._reap_expired_sessions_locked()
    await runtime._wait_for_session_cleanups(cleanup)
    assert set(runtime._sessions) == {"legacy"}
    await runtime.shutdown()


@pytest.mark.parametrize(
    "field,value",
    [
        ("workspace_max_sessions", 0),
        ("workspace_max_sessions", True),
        ("idle_ttl_sec", 0),
        ("idle_ttl_sec", 86401),
    ],
)
def test_workspace_limit_fields_validate_ranges(field, value):
    with pytest.raises(ValueError):
        _make_spec(**{field: value})


@pytest.mark.anyio
async def test_workspace_capacity_remains_reserved_until_backend_cleanup_finishes(
    logger,
):
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0)
    context = ActionContext(
        instance_uuid="instance", workspace_uuid="a", placement_generation=1
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def stop(session):
        entered.set()
        await release.wait()

    backend.stop_session = stop
    await runtime.create_session(
        _make_spec("closing", workspace_max_sessions=1), action_context=context
    )
    deleting = asyncio.create_task(runtime.delete_session("closing"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(BoxCapacityExceededError, match="Workspace"):
            await runtime.create_session(
                _make_spec("replacement", workspace_max_sessions=1),
                action_context=context,
            )
        release.set()
        await deleting
        await runtime.create_session(
            _make_spec("replacement", workspace_max_sessions=1), action_context=context
        )
    finally:
        release.set()
        await asyncio.gather(deleting, return_exceptions=True)
        await runtime.shutdown()


def test_limit_capabilities_do_not_claim_unsupported_resources(logger):
    runtime = BoxRuntime(logger)
    assert runtime._limit_capabilities("e2b") == {
        "timeout_sec": True,
        "idle_ttl_sec": True,
        "max_sessions": True,
        "cpus": False,
        "memory_mb": False,
        "pids_limit": False,
        "workspace_quota_mb": True,
    }
    from langbot_plugin.box.nsjail_backend import NsjailBackend

    docker = DockerBackend(logger)
    docker.configure({"cpu_limit_enabled": False})
    assert runtime._limit_capabilities("docker", docker)["cpus"] is False
    jail = NsjailBackend(logger)
    for v1, v2 in ((False, False), (True, False), (False, True)):
        jail._cgroup_v1_available, jail._cgroup_v2_available = v1, v2
        caps = runtime._limit_capabilities("nsjail", jail)
        assert caps["workspace_quota_mb"]
        assert caps["cpus"] == caps["memory_mb"] == caps["pids_limit"] == (v1 or v2)


@pytest.mark.anyio
async def test_new_short_idle_ttl_wakes_reaper_waiting_on_long_interval(
    logger, monkeypatch
):
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0)
    waiting, short_reaped = asyncio.Event(), asyncio.Event()
    original_wait = runtime._reaper_wakeup.wait
    original_stop = backend.stop_session

    async def observe_wait():
        waiting.set()
        return await original_wait()

    async def observe_stop(session):
        await original_stop(session)
        if session.session_id == "short-ttl":
            short_reaped.set()

    monkeypatch.setattr(runtime._reaper_wakeup, "wait", observe_wait)
    backend.stop_session = observe_stop
    try:
        await runtime.create_session(
            _make_spec("long-ttl", persistent=True, idle_ttl_sec=60),
            action_context=_CTX,
        )
        await asyncio.wait_for(waiting.wait(), timeout=1)
        await runtime.create_session(
            _make_spec("short-ttl", persistent=True, idle_ttl_sec=1),
            action_context=_CTX,
        )
        await asyncio.wait_for(short_reaped.wait(), timeout=3)
        assert set(runtime._sessions) == {"long-ttl"}
    finally:
        await runtime.shutdown()


@pytest.mark.anyio
async def test_bound_generation_never_creates_missing_session(logger):
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend])
    with pytest.raises(BoxSessionNotFoundError, match="generation"):
        await runtime.execute(
            _make_spec("missing", expected_session_generation="old"),
            action_context=_CTX,
        )
    assert backend.started_sessions == 0
    await runtime.shutdown()


@pytest.mark.anyio
async def test_bound_generation_rejects_recreated_box_with_reused_backend_name(logger):
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend])
    try:
        first = await runtime.create_session(
            _make_spec("same-key"), action_context=_CTX
        )
        await runtime.delete_session("same-key")
        second = await runtime.create_session(
            _make_spec("same-key"), action_context=_CTX
        )
        # Docker can reuse its deterministic container name on a new creation.
        runtime._sessions["same-key"].info.backend_session_id = first[
            "backend_session_id"
        ]
        assert first["session_generation"] != second["session_generation"]
        with pytest.raises(BoxSessionNotFoundError, match="generation"):
            await runtime.execute(
                _make_spec(
                    "same-key", expected_session_generation=first["session_generation"]
                ),
                action_context=_CTX,
            )
        assert backend.started_sessions == 2
        result = await runtime.execute(
            _make_spec(
                "same-key", expected_session_generation=second["session_generation"]
            ),
            action_context=_CTX,
        )
        assert result.ok
        assert backend.started_sessions == 2
    finally:
        await runtime.shutdown()


@pytest.mark.anyio
async def test_runtime_facts_aggregate_sessions_without_identifiers(logger, tmp_path):
    backend = FakeBackend(logger)
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[backend], data_dir=tmp_path / "box")
        await runtime.create_session(_make_spec("facts-a"), action_context=_CTX)
        await runtime.create_session(_make_spec("facts-a"), action_context=_CTX)
        facts = await runtime.get_runtime_facts()

    assert facts["sessions"]["total"] == 1
    assert facts["sessions"]["by_credential_source"] == {"local": 1}
    assert facts["sessions"]["memory_mb_allocated"] > 0
    assert facts["counters"] == {"session.started.local": 1}
    assert facts["usage_outbox"] == {"pending": 0, "error": None}
    assert facts["admission"]["required"] is False
    assert facts["uptime_sec"] >= 0
    serialized = json.dumps(facts)
    assert "facts-a" not in serialized
    assert "workspace" not in json.dumps(facts["sessions"])


def test_bounded_counter_caps_distinct_keys():
    from langbot_plugin.box.facts import BoundedCounter

    counter = BoundedCounter(max_keys=2)
    for key in ("a", "b", "c", "d", "a"):
        counter.add(key)

    assert counter.snapshot() == {"a": 2, "b": 1, "other": 2}


@pytest.mark.anyio
async def test_runtime_facts_count_running_platform_units(logger, tmp_path):
    runtime = BoxRuntime(logger, backends=[FakeBackend(logger)], data_dir=tmp_path)
    try:
        for name, source, cpu, memory in [
            ("standard", "platform", 1, 512),
            ("cpu", "platform", 1.5, 512),
            ("memory", "platform", 1, 1025),
            ("paused", "platform", 2, 1024),
            ("byo", "workspace", 4, 2048),
        ]:
            await runtime.create_session(_make_spec(name), action_context=_CTX)
            info = runtime._sessions[name].info
            info.credential_source, info.cpus, info.memory_mb = source, cpu, memory
        runtime._paused_session_ids.add("paused")
        facts = await runtime.get_runtime_facts()
        assert facts["sessions"]["platform_units_used"] == 6
    finally:
        await runtime.shutdown()


@pytest.mark.anyio
async def test_runtime_facts_collect_counters_from_every_backend_instance(
    logger, tmp_path
):
    from langbot_plugin.box.e2b_backend import E2BSandboxBackend
    from langbot_plugin.box.facts import BoundedCounter
    from langbot_plugin.box.models import E2BConnectionConfig

    default = FakeBackend(logger)
    default.event_counts = BoundedCounter()
    with mock.patch("os.getenv", return_value=""):
        runtime = BoxRuntime(logger, backends=[default], data_dir=tmp_path / "box")
    assert default.event_counts is runtime.backend_event_counts

    # Cloud sessions run on a backend built for the session's connection config.
    with mock.patch.object(E2BSandboxBackend, "initialize", mock.AsyncMock()):
        per_session = await runtime._get_backend(
            "e2b", e2b_config=E2BConnectionConfig(api_key="k")
        )
    assert per_session is not default
    per_session.event_counts.add("command.success")
    default.event_counts.add("resume.connected")

    facts = await runtime.get_runtime_facts()
    assert facts["backend_counters"] == {"command.success": 1, "resume.connected": 1}


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["timeout", "delete", "cleanup_failed"])
async def test_bound_execute_during_timeout_cleanup(logger, outcome):
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend])
    first = await runtime.create_session(_make_spec(), action_context=_CTX)
    old = first["session_generation"]
    bound = _make_spec(expected_session_generation=old)
    backend.exec_status = BoxExecutionStatus.TIMED_OUT
    stopping, release = asyncio.Event(), asyncio.Event()

    async def stop(session):
        stopping.set()
        await release.wait()
        if outcome == "cleanup_failed":
            raise BoxError("stop failed")
        await backend._stop_session(session)

    backend.stop_session.side_effect = stop
    wait = mock.AsyncMock(wraps=runtime._wait_for_session_cleanup)
    runtime._wait_for_session_cleanup = wait
    first_exec = asyncio.create_task(runtime.execute(bound, _CTX))
    try:
        await asyncio.wait_for(stopping.wait(), 2)
        if outcome == "delete":
            # Delete takes the operation lock before the second execution.
            deletion = asyncio.create_task(runtime.delete_session("s1"))
            await _wait_until(lambda: wait.await_count == 2)
        second = asyncio.create_task(runtime.execute(bound, _CTX))
        if outcome == "delete":
            await asyncio.sleep(0)
        else:
            await _wait_until(lambda: wait.await_count == 2)
        assert not second.done()
    finally:
        release.set()

    if outcome == "cleanup_failed":
        with pytest.raises(BoxExecutionOutcomeUnknownError, match="stop failed"):
            await first_exec
        with pytest.raises(BoxError, match="stop failed") as caught:
            await second
        assert not isinstance(caught.value, BoxSessionRetiredByTimeoutError)
        backend.stop_session.side_effect = backend._stop_session
        await runtime.delete_session("s1")
    else:
        assert (await first_exec).status == BoxExecutionStatus.TIMED_OUT
        if outcome == "delete":
            await deletion
            with pytest.raises(BoxSessionNotFoundError) as caught:
                await second
            assert not isinstance(caught.value, BoxSessionRetiredByTimeoutError)
        else:
            with pytest.raises(BoxSessionRetiredByTimeoutError) as caught:
                await second
            assert caught.value.retired_generation == old
    assert len(backend.exec_calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("delete", [False, True])
async def test_bound_execute_queued_before_timeout(logger, delete):
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend])
    first = await runtime.create_session(_make_spec(), action_context=_CTX)
    old = first["session_generation"]
    bound = _make_spec(expected_session_generation=old)
    started, finish_exec, finish_stop = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    backend.exec_status = BoxExecutionStatus.TIMED_OUT
    execute = backend.exec

    async def blocked_exec(session, spec):
        started.set()
        await finish_exec.wait()
        return await execute(session, spec)

    async def stop(session):
        await finish_stop.wait()
        await backend._stop_session(session)

    backend.exec = blocked_exec
    backend.stop_session.side_effect = stop
    wait = mock.AsyncMock(wraps=runtime._wait_for_session_cleanup)
    runtime._wait_for_session_cleanup = wait
    first_exec = asyncio.create_task(runtime.execute(bound, _CTX))
    try:
        await asyncio.wait_for(started.wait(), 2)
        second = asyncio.create_task(runtime.execute(bound, _CTX))
        await _wait_until(lambda: runtime._active_exec_counts["s1"] == 2)
        finish_exec.set()
        await _wait_until(lambda: wait.await_count == 2)
        if delete:
            deletion = asyncio.create_task(runtime.delete_session("s1"))
            await _wait_until(lambda: wait.await_count == 3)
        assert not second.done()
    finally:
        finish_exec.set()
        finish_stop.set()

    assert (
        await asyncio.wait_for(first_exec, 2)
    ).status == BoxExecutionStatus.TIMED_OUT
    if delete:
        await asyncio.wait_for(deletion, 2)
        with pytest.raises(BoxSessionNotFoundError) as caught:
            await asyncio.wait_for(second, 2)
        assert not isinstance(caught.value, BoxSessionRetiredByTimeoutError)
    else:
        with pytest.raises(BoxSessionRetiredByTimeoutError) as caught:
            await asyncio.wait_for(second, 2)
        assert caught.value.retired_generation == old
    assert len(backend.exec_calls) == 1


@pytest.mark.anyio
async def test_timeout_recovery_rejects_different_default_backend(logger):
    backend_a = FakeBackend(logger, name="docker")
    backend_b = FakeBackend(logger, name="nsjail")
    backend_a.start_session = mock.AsyncMock(wraps=backend_a.start_session)
    runtime = BoxRuntime(logger, backends=[backend_a, backend_b])
    first = await runtime.create_session(
        _make_spec(backend=backend_b.name), action_context=_CTX
    )
    old = first["session_generation"]
    backend_b.exec_status = BoxExecutionStatus.TIMED_OUT
    bound = _make_spec(backend=backend_b.name, expected_session_generation=old)
    assert (await runtime.execute(bound, _CTX)).status == BoxExecutionStatus.TIMED_OUT

    with pytest.raises(BoxSessionNotFoundError):
        await runtime.create_session(
            _make_spec(recover_from_generation=old), action_context=_CTX
        )
    backend_a.start_session.assert_not_awaited()
    (retirement,) = runtime._timeout_retirements.snapshot()
    assert retirement.retired_generation == old
    assert retirement.backend_name == backend_b.name
    assert retirement.successor_generation is None


@pytest.mark.anyio
@pytest.mark.parametrize("invalidate", ["delete", "replace", "placement", "none"])
async def test_timeout_retirement_successor(logger, invalidate):
    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend])
    first = await runtime.create_session(_make_spec(), action_context=_CTX)
    old = first["session_generation"]
    bound = _make_spec(expected_session_generation=old)
    backend.exec_status = BoxExecutionStatus.TIMED_OUT
    await runtime.execute(bound, action_context=_CTX)
    if invalidate == "delete":
        with pytest.raises(BoxSessionNotFoundError):
            await runtime.delete_session("s1")
    elif invalidate == "replace":
        await runtime.create_session(_make_spec(), action_context=_CTX)
    elif invalidate == "placement":
        newer = _CTX.model_copy(update={"placement_generation": 2})
        with pytest.raises(BoxSessionNotFoundError):
            await runtime.execute(bound, action_context=newer)
    recovery = _make_spec(recover_from_generation=old)
    if invalidate != "none":
        with pytest.raises(BoxSessionNotFoundError):
            await runtime.create_session(recovery, action_context=_CTX)
        return
    for _ in range(2):
        with pytest.raises(BoxSessionRetiredByTimeoutError) as caught:
            await runtime.execute(bound, action_context=_CTX)
        assert caught.value.retired_generation == old
        a, b = await asyncio.gather(
            *(runtime.create_session(recovery, action_context=_CTX) for _ in range(2))
        )
        assert a["session_generation"] == b["session_generation"] != old
    assert backend.started_sessions == 2


def test_generation_fence_capacity_metrics(caplog):
    from langbot_plugin.box.errors import BoxFenceCapacityError, BoxStalePlacementError
    from langbot_plugin.box.server import BoxGenerationFence

    fence = BoxGenerationFence(max_records=10)
    for index in range(10):
        fence.observe(_CTX.model_copy(update={"workspace_uuid": str(index)}))
    with pytest.raises(BoxFenceCapacityError):
        fence.observe(_CTX)
    assert fence.active_workspace_records == 10
    assert fence.rejected_capacity_count == 1
    assert "box.fence.approaching_capacity" in caplog.text
    assert "box.fence.capacity_rejected" in caplog.text
    original = _CTX.model_copy(update={"workspace_uuid": "0"})
    assert fence.observe(original.model_copy(update={"placement_generation": 2}))
    with pytest.raises(BoxStalePlacementError):
        fence.observe(original)


@pytest.mark.anyio
async def test_retired_upload_cannot_hold_or_release_replacement_lease(logger):
    from langbot_plugin.box.tenancy import namespace_session_id

    backend = FakeBackend(logger)
    backend.upload_file = mock.AsyncMock()
    runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=1)
    sid = namespace_session_id(_CTX, "shared")
    spec = _make_spec(sid)
    released, finish = asyncio.Event(), asyncio.Event()

    exits = 0

    class DelayUploadExit(asyncio.Lock):
        async def __aexit__(self, *args):
            nonlocal exits
            await super().__aexit__(*args)
            if asyncio.current_task() is upload:
                exits += 1
                if exits == 2:
                    released.set()
                    await finish.wait()

    await runtime.create_session(spec, _CTX)
    runtime._sessions[sid].lock = DelayUploadExit()
    upload = asyncio.create_task(
        runtime.upload_file(sid, "/workspace/file", b"x", _CTX)
    )
    try:
        await asyncio.wait_for(released.wait(), 2)
        assert runtime._session_leases[sid] == 1
        await asyncio.wait_for(runtime.delete_session(sid), 3)
        await runtime.create_session(spec, _CTX)
        replacement = runtime._sessions[sid]
        replacement.info.last_used_at -= dt.timedelta(seconds=5)
        async with runtime._lock:
            cleanups = await runtime._reap_expired_sessions_locked()
        assert len(cleanups) == 1
        await asyncio.gather(*cleanups)
        await runtime.create_session(spec, _CTX)
        async with runtime._sessions[sid].lock:
            current = asyncio.create_task(
                runtime.upload_file(sid, "/workspace/new", b"y", _CTX)
            )
            await _wait_until(lambda: runtime._session_leases[sid] == 1)
            finish.set()
            await upload
            assert runtime._session_leases[sid] == 1
        await current
        assert not runtime._session_leases
    finally:
        finish.set()
        await upload
        await runtime.shutdown()


@pytest.mark.anyio
async def test_failed_start_cleanup_error_retries_without_releasing_slot(
    logger, tmp_path
):
    from langbot_plugin.box.start_recovery import FailedStartAttempt

    backend = FakeBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend], session_ttl_sec=0)
    key = (_CTX.instance_uuid, _CTX.workspace_uuid)
    root = tmp_path / "owned"
    root.mkdir()
    owner = (str(root), root.stat().st_dev, root.stat().st_ino)
    attempt = FailedStartAttempt("failed", backend, key, owner)
    runtime._failed_start_workspaces["failed"] = attempt
    runtime._workspace_reserved_sessions[key] = {"failed"}
    entered, resume = asyncio.Event(), asyncio.Event()

    async def stopped(record):
        assert record is attempt and not runtime._lock.locked()
        entered.set()
        await resume.wait()
        return StartProbeResult.STOPPED

    backend.probe_failed_start = mock.AsyncMock(side_effect=stopped)
    with mock.patch(
        "langbot_plugin.box.file_io.remove_owned_workspace", side_effect=PermissionError
    ):
        first = asyncio.create_task(runtime._reconcile_failed_starts())
        await asyncio.wait_for(entered.wait(), 2)
        await runtime._reconcile_failed_starts()
        resume.set()
        await first
    assert attempt.last_error == "PermissionError"
    assert root.exists() and runtime._workspace_reserved_sessions[key] == {"failed"}
    assert runtime.event_counts.snapshot()["box.failed_start.cleanup_error"] == 1
    await runtime._reconcile_failed_starts()
    backend.probe_failed_start.assert_awaited_once()
    attempt.next_probe_at = 0
    await runtime._reconcile_failed_starts()
    assert (
        not runtime._failed_start_workspaces
        and not runtime._workspace_reserved_sessions
    )
    assert not root.exists()


@pytest.mark.anyio
async def test_docker_probe_requires_conclusive_evidence(logger):
    from langbot_plugin.box.backend import _CommandResult
    from langbot_plugin.box.start_recovery import FailedStartAttempt

    backend = DockerBackend(logger)
    attempt = FailedStartAttempt(
        "sid", backend, None, ("unused", 1, 2), container_name="attempt"
    )
    assert (
        await BaseSandboxBackend.probe_failed_start(backend, attempt)
        == StartProbeResult.UNKNOWN
    )
    backend._run_command = mock.AsyncMock(
        side_effect=[
            _CommandResult(-1, "", "", timed_out=True),
            _CommandResult(1, "", "not found"),
            _CommandResult(0, "running", ""),
            _CommandResult(0, "exited", ""),
        ]
    )
    for expected in (
        StartProbeResult.UNKNOWN,
        StartProbeResult.UNKNOWN,
        StartProbeResult.LIVE,
        StartProbeResult.STOPPED,
    ):
        assert await backend.probe_failed_start(attempt) == expected
        assert backend._run_command.call_args.args[0][-1] == "attempt"


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["host", "nsjail"])
async def test_unpublished_backend_start_cleans_temporary_directory(
    logger, tmp_path, kind
):
    from pathlib import Path

    from langbot_plugin.box.host_backend import HostProcessBackend
    from langbot_plugin.box.nsjail_backend import NsjailBackend
    from langbot_plugin.box.start_recovery import FailedStartAttempt

    spec = _make_spec("partial")
    if kind == "host":
        backend = HostProcessBackend(logger)
        backend.is_available = mock.AsyncMock(return_value=True)
        failure = mock.patch("os.makedirs", side_effect=PermissionError)
    else:
        backend = NsjailBackend(logger, base_dir=str(tmp_path))
        failure = mock.patch.object(Path, "write_text", side_effect=PermissionError)
    with failure, pytest.raises(PermissionError):
        await backend.start_session(spec)
    assert spec._start_backend_session_id and spec._start_session_dir
    attempt = FailedStartAttempt(
        spec.session_id,
        backend,
        None,
        ("unused", 1, 2),
        backend_session_id=spec._start_backend_session_id,
        session_dir=spec._start_session_dir,
    )
    assert await backend.probe_failed_start(attempt) == StartProbeResult.NEVER_STARTED
    assert not Path(attempt.session_dir).exists()


@pytest.mark.parametrize("limit, ttl", [(0, 1), (-1, 1), (1, 0), (1, -0.1)])
def test_timeout_retirement_invalid_limits(limit, ttl):
    with pytest.raises(ValueError):
        timeout_retirement.TimeoutRetirementRegistry(max_records=limit, ttl_sec=ttl)


def test_timeout_retirement_limits():
    registry = timeout_retirement.TimeoutRetirementRegistry()
    assert (registry.max_records, registry.ttl_sec) == (10_000, 900)
    registry = timeout_retirement.TimeoutRetirementRegistry(max_records=1, ttl_sec=0.01)
    assert (registry.max_records, registry.ttl_sec) == (1, 0.01)


def test_timeout_retirement_evicts_oldest_record():
    registry = timeout_retirement.TimeoutRetirementRegistry(max_records=2)
    workspace = ("instance", "workspace")
    for session in ("first", "second", "third"):
        registry.record(workspace, 1, session, "g")
    assert registry.match(workspace, 1, "first", "g") is None
    for session in ("second", "third"):
        assert registry.match(workspace, 1, session, "g").session_id == session


def test_timeout_retirement_expires_at_deadline_or_placement_change(monkeypatch):
    clock = mock.Mock()
    monkeypatch.setattr(timeout_retirement, "time", clock)
    registry = timeout_retirement.TimeoutRetirementRegistry()
    workspace = ("instance", "workspace")
    clock.monotonic.return_value = 100
    registry.record(workspace, 1, "session", "g")
    registry.record(workspace, 1, "moved", "g")
    clock.monotonic.return_value = 999.99
    assert registry.match(workspace, 1, "session", "g").expires_at == 1000
    assert registry.match(workspace, 2, "moved", "g") is None
    assert registry.match(workspace, 1, "moved", "g") is None
    clock.monotonic.return_value = 1000
    assert registry.match(workspace, 1, "session", "g") is None
