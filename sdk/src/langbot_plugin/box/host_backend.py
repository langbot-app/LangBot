from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import logging
import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from typing import TYPE_CHECKING

from ..runtime import bounded_executor
from .backend import BaseSandboxBackend, _CommandResult
from .errors import BoxError, BoxValidationError
from .models import (
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxHostMountMode,
    BoxSessionInfo,
    BoxSpec,
)
from .security import validate_sandbox_security
from .start_recovery import FailedStartAttempt, StartProbeResult
from .windows_job import WindowsJob

if TYPE_CHECKING:
    from .file_operations import FileRequest

_UTC = dt.timezone.utc
_INHERITED_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM")
_WINDOWS_ENV_KEYS = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "ProgramFiles",
    "PSModulePath",
)
_WINDOWS = os.name == "nt"


@dataclasses.dataclass(slots=True)
class _HostSession:
    root_path: str
    home_path: str
    tmp_path: str
    workspace_path: str
    mounts: tuple[tuple[str, str], ...]


class _HostManagedProcess:
    """Process facade whose terminate/kill operations cover its process group."""

    def __init__(
        self, process: asyncio.subprocess.Process, job: WindowsJob | None = None
    ):
        self._process = process
        self._job = job
        self.stdin = process.stdin
        self.stdout = process.stdout
        self.stderr = process.stderr

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    def terminate(self) -> None:
        if self._job is not None:
            self._job.terminate()
        else:
            os.killpg(self._process.pid, signal.SIGTERM)

    def kill(self) -> None:
        if self._job is not None:
            self._job.terminate()
        else:
            os.killpg(self._process.pid, signal.SIGKILL)

    async def wait(self) -> int:
        result = await self._process.wait()
        if self._job is not None:
            self._job.close()
        return result


class HostProcessBackend(BaseSandboxBackend):
    """Explicitly unsafe backend that runs Box commands on the Runtime host."""

    execution_scoped_mounts = True
    name = "host"
    uses_host_windows_cleanup = True
    reports_host_shell = True
    unsafe_direct_execution = True

    def __init__(self, logger: logging.Logger):
        super().__init__(logger)
        self._shell, self._shell_kind = self._select_shell()
        self._sessions: dict[str, _HostSession] = {}

    @staticmethod
    def _select_shell() -> tuple[str | None, str]:
        if not _WINDOWS:
            return shutil.which("sh"), "sh"

        def _is_usable_unix_shell(path: str | None) -> bool:
            if not path:
                return False
            normalized = path.replace("\\", "/").lower()
            return (
                "/windows/system32/" not in normalized
                and "/microsoft/windowsapps/" not in normalized
            )

        for name in ("bash.exe", "sh.exe"):
            executable = shutil.which(name)
            if _is_usable_unix_shell(executable):
                assert executable is not None
                return executable, "git-bash"
            for variable, suffix in (
                ("ProgramFiles", ("Git",)),
                ("LOCALAPPDATA", ("Programs", "Git")),
            ):
                root = os.environ.get(variable)
                if root:
                    for rel in (("bin", name), ("usr", "bin", name)):
                        candidate = os.path.join(root, *suffix, *rel)
                        if os.path.isfile(candidate):
                            return candidate, "git-bash"
        return shutil.which("powershell.exe"), "powershell"

    @staticmethod
    def _process_options() -> dict:
        if sys.platform == "win32":
            return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        return {"start_new_session": True}

    @staticmethod
    async def _attach_job(process: asyncio.subprocess.Process) -> WindowsJob | None:
        if not _WINDOWS:
            return None
        try:
            return WindowsJob(process.pid)
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            raise

    async def initialize(self):
        self.logger.warning(
            "LangBot Box host backend is UNSAFE: commands run with the Box "
            "Runtime user's host permissions and have no filesystem, network, "
            "process, or resource isolation"
        )

    async def is_available(self) -> bool:
        return (os.name == "posix" or _WINDOWS) and self._shell is not None

    async def get_readiness(
        self,
        *,
        workspace_path: str | None = None,
        strict: bool = False,
    ) -> dict:
        return {
            "available": await self.is_available(),
            "shell": self._shell_kind if self._shell else None,
            "unsafe_direct_execution": True,
            "cgroup_v2": False,
            "namespace_isolation": False,
            "mount_isolation": False,
            "network_isolation": False,
            "hard_workspace_quota": False,
            "hard_read_only_mount_quota": False,
            "bounded_ephemeral_storage": False,
            "inode_quota": False,
        }

    async def probe_failed_start(self, attempt: FailedStartAttempt) -> StartProbeResult:
        if not attempt.backend_session_id:
            return StartProbeResult.UNKNOWN
        if attempt.backend_session_id in self._sessions:
            return StartProbeResult.LIVE
        # Host processes are only spawned by exec after session publication.
        if attempt.session_dir:
            try:
                await bounded_executor.run_blocking_cleanup(
                    shutil.rmtree, attempt.session_dir
                )
            except FileNotFoundError:
                pass
        return StartProbeResult.NEVER_STARTED

    async def start_session(self, spec: BoxSpec) -> BoxSessionInfo:
        backend_session_id = f"host-{uuid.uuid4().hex[:12]}"
        spec._start_backend_session_id = backend_session_id
        spec._start_session_dir = None
        if not await self.is_available():
            raise BoxError("host backend requires sh, Git Bash, or PowerShell")
        validate_sandbox_security(spec)

        root_path = tempfile.mkdtemp(prefix="langbot-box-host-")
        spec._start_session_dir = root_path
        home_path = os.path.join(root_path, "home")
        tmp_path = os.path.join(root_path, "tmp")
        os.makedirs(home_path)
        os.makedirs(tmp_path)

        if spec.host_path and spec.host_path_mode != BoxHostMountMode.NONE:
            workspace_path = os.path.realpath(spec.host_path)
            os.makedirs(workspace_path, exist_ok=True)
        else:
            workspace_path = os.path.join(root_path, "workspace")
            os.makedirs(workspace_path)

        mounts = {posixpath.normpath(spec.mount_path): workspace_path}
        for mount in spec.extra_mounts:
            if mount.mode != BoxHostMountMode.NONE:
                mounts[posixpath.normpath(mount.mount_path)] = os.path.realpath(
                    mount.host_path
                )
        ordered_mounts = tuple(
            sorted(mounts.items(), key=lambda item: len(item[0]), reverse=True)
        )

        self._sessions[backend_session_id] = _HostSession(
            root_path=root_path,
            home_path=home_path,
            tmp_path=tmp_path,
            workspace_path=workspace_path,
            mounts=ordered_mounts,
        )

        now = dt.datetime.now(_UTC)
        return BoxSessionInfo(
            session_id=spec.session_id,
            backend_name=self.name,
            backend_session_id=backend_session_id,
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

    def _file_workspace_root(self, session: BoxSessionInfo) -> str:
        return self._require_session(session).workspace_path

    def _execution_state(self, session: BoxSessionInfo, spec: BoxSpec) -> _HostSession:
        state = self._require_session(session)
        mounts = {posixpath.normpath(spec.mount_path): state.workspace_path}
        mounts.update(
            {
                mount.mount_path: os.path.realpath(mount.host_path)
                for mount in spec.extra_mounts
                if mount.mode != BoxHostMountMode.NONE
            }
        )
        return dataclasses.replace(
            state,
            mounts=tuple(
                sorted(mounts.items(), key=lambda item: len(item[0]), reverse=True)
            ),
        )

    async def execute_file_operation(
        self, session: BoxSessionInfo, request: FileRequest, spec: BoxSpec
    ) -> BoxExecutionResult:
        from . import _file_guest
        from .file_operations import (
            FILE_MUTATIONS,
            GREP_REGEX_TIMEOUT_SECONDS,
            worker_input,
        )

        state = self._execution_state(session, spec)
        # Use the most specific execution-scoped mount, just like exec, but
        # do not allow an unmapped virtual path to become a Runtime host path.
        mount = next(
            (
                pair
                for pair in state.mounts
                if request.path == pair[0] or request.path.startswith(pair[0] + "/")
            ),
            None,
        )
        if mount is None:
            raise BoxValidationError("Box file path has no host mount")
        self._map_path(state, request.path)
        if request.op in FILE_MUTATIONS:
            mode = next(
                (m.mode for m in spec.extra_mounts if m.mount_path == mount[0]),
                session.host_path_mode,
            )
            if mode == BoxHostMountMode.READ_ONLY:
                raise BoxValidationError("Box file operation requires a writable mount")

        # An isolated interpreter avoids the guest shell, its startup files,
        # PATH resolution and command-line limits for large file contents.
        start = dt.datetime.now(_UTC)
        timeout_sec: int | float = spec.timeout_sec
        bounded_win_grep = _WINDOWS and request.op == "grep"
        if bounded_win_grep:
            timeout_sec = min(
                float(spec.timeout_sec),
                max(2.0, GREP_REGEX_TIMEOUT_SECONDS + 1.75),
            )
        result = await self._run_process(
            [sys.executable, "-I", "-S", os.path.abspath(_file_guest.__file__)],
            cwd=state.root_path,
            env=self._build_env(state, {}),
            timeout_sec=timeout_sec,
            input_data=worker_input(request, mount=mount),
        )
        if bounded_win_grep and result.timed_out:
            duration_ms = int((dt.datetime.now(_UTC) - start).total_seconds() * 1000)
            return BoxExecutionResult(
                session_id=session.session_id,
                backend_name=self.name,
                status=BoxExecutionStatus.COMPLETED,
                exit_code=0,
                stdout=json.dumps({"ok": False, "error": "Regex search timed out"}),
                stderr="",
                duration_ms=duration_ms,
            )
        return self._execution_result(session, spec, result, start)

    async def exec(self, session: BoxSessionInfo, spec: BoxSpec) -> BoxExecutionResult:
        state = self._execution_state(session, spec)
        workdir = self._map_path(state, spec.workdir)
        os.makedirs(workdir, exist_ok=True)
        command = self._rewrite_shell_paths(state, spec.cmd)
        start = dt.datetime.now(_UTC)

        self.logger.info(
            "LangBot Box host exec: session_id=%s workdir=%s timeout_sec=%s "
            "env_keys=%s cmd=%s",
            session.session_id,
            spec.workdir,
            spec.timeout_sec,
            sorted(spec.env),
            self._preview(spec.cmd),
        )
        result = await self._run_shell(
            command,
            cwd=workdir,
            env=self._build_env(state, spec.env),
            timeout_sec=spec.timeout_sec,
        )
        return self._execution_result(session, spec, result, start)

    def _execution_result(
        self,
        session: BoxSessionInfo,
        spec: BoxSpec,
        result: _CommandResult,
        start: dt.datetime,
    ) -> BoxExecutionResult:
        duration_ms = int((dt.datetime.now(_UTC) - start).total_seconds() * 1000)
        if result.timed_out:
            return BoxExecutionResult(
                session_id=session.session_id,
                backend_name=self.name,
                status=BoxExecutionStatus.TIMED_OUT,
                exit_code=None,
                stdout=result.stdout,
                stderr=result.stderr
                or f"Command timed out after {spec.timeout_sec} seconds.",
                duration_ms=duration_ms,
            )
        return BoxExecutionResult(
            session_id=session.session_id,
            backend_name=self.name,
            status=BoxExecutionStatus.COMPLETED,
            exit_code=result.return_code,
            stdout=result.stdout,
            stderr=result.stderr,
            duration_ms=duration_ms,
        )

    async def start_managed_process(
        self, session: BoxSessionInfo, spec
    ) -> _HostManagedProcess:
        state = self._require_session(session)
        cwd = self._map_path(state, spec.cwd)
        os.makedirs(cwd, exist_ok=True)
        command = self._map_path(state, spec.command)
        args = [self._rewrite_argument_paths(state, arg) for arg in spec.args]
        process = await asyncio.create_subprocess_exec(
            command,
            *args,
            cwd=cwd,
            env=self._build_env(state, spec.env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **self._process_options(),
        )
        return _HostManagedProcess(process, await self._attach_job(process))

    async def stop_session(self, session: BoxSessionInfo):
        state = self._sessions.pop(session.backend_session_id, None)
        if state is not None:
            shutil.rmtree(state.root_path, ignore_errors=True)

    async def is_session_alive(self, session: BoxSessionInfo) -> bool:
        return session.backend_session_id in self._sessions

    def _require_session(self, session: BoxSessionInfo) -> _HostSession:
        state = self._sessions.get(session.backend_session_id)
        if state is None:
            raise BoxError(f"host session {session.session_id} is not available")
        return state

    @staticmethod
    def _map_path(state: _HostSession, path: str) -> str:
        if _WINDOWS:
            path = path.replace("\\", "/")
        normalized = posixpath.normpath(path)
        claimed_mount = False
        for mount_path, host_path in state.mounts:
            if path == mount_path or path.startswith(f"{mount_path}/"):
                claimed_mount = True
            if normalized == mount_path or normalized.startswith(f"{mount_path}/"):
                relative = normalized[len(mount_path) :].lstrip("/")
                candidate = os.path.realpath(os.path.join(host_path, relative))
                try:
                    if os.path.commonpath((candidate, host_path)) != host_path:
                        raise BoxValidationError(
                            f"host backend path escapes mount {mount_path}"
                        )
                except ValueError as exc:
                    raise BoxValidationError(
                        f"host backend path escapes mount {mount_path}"
                    ) from exc
                return candidate
        if claimed_mount:
            raise BoxValidationError("host backend path escapes its mounted workspace")
        return path

    def _rewrite_shell_paths(self, state: _HostSession, command: str) -> str:
        if _WINDOWS:
            if self._shell_kind == "powershell" and re.search(
                r"<<|\bcommand -v\b", command
            ):
                raise BoxValidationError(
                    "POSIX shell scripts and native file tools require Git Bash on Windows; "
                    "the active host shell is PowerShell"
                )
            mounts = tuple(
                (mount, host.replace("\\", "/")) for mount, host in state.mounts
            )
            if any(not re.fullmatch(r"[\w ./:-]+", host) for _, host in mounts):
                raise BoxValidationError(
                    "host backend mount path contains shell-special characters"
                )
            state = dataclasses.replace(state, mounts=mounts)
            return self._replace_mount_paths(state, command, shell=self._shell_kind)
        for _, host_path in state.mounts:
            if shlex.quote(host_path) != host_path:
                raise BoxValidationError(
                    "host backend requires mount paths without shell-special characters"
                )
        return self._replace_mount_paths(state, command)

    @classmethod
    def _rewrite_argument_paths(cls, state: _HostSession, value: str) -> str:
        return cls._replace_mount_paths(state, value)

    @staticmethod
    def _replace_mount_paths(
        state: _HostSession, value: str, *, shell: str | None = None
    ) -> str:
        if not state.mounts:
            return value
        alternatives = "|".join(re.escape(item[0]) for item in state.mounts)
        pattern = re.compile(rf"(?P<mount>{alternatives})(?=/|$|[^A-Za-z0-9_.-])")
        mapped = dict(state.mounts)

        def replace(match):
            host = mapped[match.group("mount")]
            if shell is None:
                return host
            quote = None
            escaped = False
            for character in value[: match.start()]:
                if escaped:
                    escaped = False
                elif (
                    character == ("`" if shell == "powershell" else "\\")
                    and quote != "'"
                ):
                    escaped = True
                elif character in ("'", '"'):
                    if quote is None:
                        quote = character
                    elif quote == character:
                        quote = None
            if shell == "powershell":
                if quote == '"':
                    return host.replace("`", "``").replace("$", "`$").replace('"', '`"')
                if quote == "'":
                    return host.replace("'", "''")
                return host.replace(" ", "` ")
            if quote == '"':
                return re.sub(r'([\\$`"])', r"\\\1", host)
            if quote == "'":
                return host.replace("'", "'\"'\"'")
            return shlex.quote(host)

        return pattern.sub(replace, value)

    @staticmethod
    def _build_env(state: _HostSession, extra: dict[str, str]) -> dict[str, str]:
        keys = _INHERITED_ENV_KEYS + (_WINDOWS_ENV_KEYS if _WINDOWS else ())
        env = {key: os.environ[key] for key in keys if key in os.environ}
        env.setdefault("PATH", os.defpath)
        env.update(
            {
                "HOME": state.home_path,
                "TMPDIR": state.tmp_path,
                "LANGBOT_BOX_WORKSPACE": state.workspace_path,
            }
        )
        env.update(extra)
        if _WINDOWS:
            env["LANGBOT_BOX_WORKSPACE"] = state.workspace_path
        return env

    async def _run_shell(
        self,
        command: str,
        *,
        cwd: str,
        env: dict[str, str],
        timeout_sec: int,
    ) -> _CommandResult:
        assert self._shell is not None
        if self._shell_kind == "git-bash":
            python = shlex.quote(sys.executable.replace("\\", "/"))
            with tempfile.TemporaryDirectory(prefix="langbot-box-script-") as directory:
                path = os.path.join(directory, "command.sh")
                with open(path, "w", encoding="utf-8", newline="\n") as script:
                    script.write(f'python3() {{ {python} "$@"; }};\n' + command + "\n")
                return await self._run_shell_args(
                    ["-l", path.replace("\\", "/")], cwd, env, timeout_sec
                )
        arguments = (
            ["-NoProfile", "-NonInteractive", "-Command"]
            if self._shell_kind == "powershell"
            else ["-lc"]
        )
        return await self._run_shell_args([*arguments, command], cwd, env, timeout_sec)

    async def _run_shell_args(self, arguments, cwd, env, timeout_sec) -> _CommandResult:
        assert self._shell is not None
        return await self._run_process([self._shell, *arguments], cwd, env, timeout_sec)

    async def _run_process(
        self,
        arguments: list[str],
        cwd: str,
        env: dict[str, str],
        timeout_sec: int | float,
        *,
        input_data: bytes | None = None,
    ) -> _CommandResult:
        process = await asyncio.create_subprocess_exec(
            *arguments,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE
            if input_data is not None
            else (asyncio.subprocess.DEVNULL if _WINDOWS else None),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **self._process_options(),
        )
        job = await self._attach_job(process)

        async def feed_and_wait():
            if input_data is not None:
                assert process.stdin is not None
                try:
                    process.stdin.write(input_data)
                    await process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    process.stdin.close()
            await process.wait()

        completion = asyncio.gather(
            feed_and_wait(),
            self._read_stream(process.stdout),
            self._read_stream(process.stderr),
        )
        timed_out = False
        try:
            # Descendants can keep output pipes open after the shell exits.
            # Keep readers alive during cleanup to preserve captured output.
            await asyncio.wait_for(asyncio.shield(completion), timeout=timeout_sec)
        except asyncio.TimeoutError:
            timed_out = True
            await self._terminate_process_group(process, job=job)
        except asyncio.CancelledError:
            await self._terminate_process_group(process, job=job)
            await completion
            raise
        finally:
            if job is not None:
                job.close()

        _, (stdout_bytes, stdout_total), (stderr_bytes, stderr_total) = await completion
        return _CommandResult(
            return_code=process.returncode if process.returncode is not None else -1,
            stdout=self._clip_captured_bytes(stdout_bytes, stdout_total),
            stderr=self._clip_captured_bytes(stderr_bytes, stderr_total),
            timed_out=timed_out,
        )

    @staticmethod
    async def _terminate_process_group(
        process: asyncio.subprocess.Process,
        *,
        timeout_sec: float = 2.0,
        job: WindowsJob | None = None,
    ) -> None:
        """Terminate the isolated group even if its shell has already exited."""
        if job is not None:
            job.terminate()
            await process.wait()
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_sec
        try:
            os.killpg(process.pid, signal.SIGTERM)
            # A shell exit does not mean descendants exited or closed their pipes.
            while True:
                os.killpg(process.pid, 0)
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.05, remaining))
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()

    @staticmethod
    def _preview(command: str) -> str:
        command = command.strip()
        return command if len(command) <= 400 else f"{command[:397]}..."
