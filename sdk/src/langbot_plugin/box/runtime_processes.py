from __future__ import annotations

import asyncio
import collections
import datetime as dt

from langbot_plugin.entities.io.context import ActionContext

from . import runtime
from .async_utils import await_shielded_bounded_cleanup, await_shielded_deferred_cancel
from .errors import (
    BoxAdmissionError,
    BoxManagedProcessConflictError,
    BoxManagedProcessNotFoundError,
    BoxSessionNotFoundError,
)
from .models import (
    BoxManagedProcessInfo,
    BoxManagedProcessSpec,
    BoxManagedProcessStatus,
)
from .tenancy import namespace_session_id


class RuntimeProcesses:
    def __init__(self, owner: runtime.BoxRuntime) -> None:
        self._runtime = owner

    def _process_session(
        self, session_id: str, expected_session_generation: str | None
    ) -> runtime._RuntimeSession:
        session = self._runtime._sessions.get(session_id)
        if (
            session is None
            or session.closing
            or (
                expected_session_generation is not None
                and session.info.session_generation != expected_session_generation
            )
        ):
            raise BoxSessionNotFoundError(f"session {session_id} not found")
        return session

    async def start_managed_process(
        self,
        session_id: str,
        spec: BoxManagedProcessSpec,
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
        require_process_absent: bool = False,
    ) -> dict:
        if self._runtime.admission_required:
            if action_context is None:
                raise BoxAdmissionError(
                    "Managed process creation requires a trusted Workspace context"
                )
            grant = await self._runtime.require_sandbox_admission(action_context)
            if grant.max_managed_processes <= 0:
                raise BoxAdmissionError(
                    "Sandbox admission grant does not permit managed processes"
                )
            expected_session_id = namespace_session_id(
                action_context, self._runtime._admission_policy.logical_session_id
            )
            if session_id != expected_session_id:
                raise BoxAdmissionError("Managed sandbox session_id is runtime-owned")
        async with self._runtime._lock:
            if self._runtime.admission_required:
                assert action_context is not None
                grant = self._runtime._require_admission_locked(action_context)
            # A process slot limits total starts, but only a session lease prevents
            # idle expiry while the backend starts a process or awaits the guest lock.
            runtime_session = self._runtime._registry.lease(
                session_id, expected_session_generation
            )
            if runtime_session is None:
                raise BoxSessionNotFoundError(f"session {session_id} not found")

        async with (
            self._runtime._session_lease(runtime_session, session_id),
            runtime_session.lock,
        ):
            await self._runtime._mount_usage(runtime_session)
            if self._runtime.admission_required:
                active_processes = sum(
                    1
                    for managed_process in runtime_session.managed_processes.values()
                    if managed_process.is_running
                )
                if active_processes >= grant.max_managed_processes:
                    raise BoxAdmissionError(
                        "Sandbox admission managed-process limit reached"
                    )
            process_id = spec.process_id
            async with self._runtime._lock:
                self._reap_completed_processes()
                if (
                    runtime_session.closing
                    or self._runtime._sessions.get(session_id) is not runtime_session
                ):
                    raise BoxSessionNotFoundError(
                        f"session {session_id} is being deleted"
                    )
                existing = runtime_session.managed_processes.get(process_id)
                if (
                    require_process_absent
                    and existing is not None
                    and existing.is_running
                ):
                    raise BoxManagedProcessConflictError(
                        f"managed process {process_id} is already running"
                    )
                self._runtime._capacity.reserve_process(runtime_session, process_id)
            managed_process = None
            try:
                if existing is not None and existing.is_running:
                    # A reconnect may legitimately replace the old generation.
                    self._runtime.logger.info(
                        "LangBot Box terminating stale managed process before restart: "
                        f"session_id={session_id} process_id={process_id}"
                    )
                    await self._terminate_managed_process(existing)
                    runtime_session.managed_processes.pop(process_id, None)
                    self._sync_managed_process_session_index(
                        session_id,
                        runtime_session,
                    )

                backend = runtime_session.backend
                process = await backend.start_managed_process(
                    runtime_session.info, spec
                )
                managed_process = runtime._ManagedProcess(
                    spec=spec,
                    process=process,
                    started_at=dt.datetime.now(runtime._UTC),
                    attach_lock=asyncio.Lock(),
                    stderr_chunks=collections.deque(),
                )
            finally:
                # After spawn, a cancelled caller may reconnect. Publish the process
                # and release its start slot together, even under lock contention.
                await await_shielded_deferred_cancel(
                    self._finish_process_start(
                        runtime_session, process_id, managed_process
                    )
                )
            return self._managed_process_to_dict(
                runtime_session.info.session_id, process_id, managed_process
            )

    async def _finish_process_start(
        self,
        runtime_session: runtime._RuntimeSession,
        process_id: str,
        managed_process: runtime._ManagedProcess | None,
    ) -> None:
        async with self._runtime._lock:
            self._runtime._capacity.finish_process_start()
            if managed_process is None:
                return
            session_id = runtime_session.info.session_id
            runtime_session.managed_processes[process_id] = managed_process
            self._runtime._registry.sync_processes(session_id, runtime_session)
            runtime_session.info.last_used_at = dt.datetime.now(runtime._UTC)
            self._runtime._track_background_task(
                asyncio.create_task(
                    self._drain_managed_process_stderr(
                        runtime_session.info.session_id, process_id, managed_process
                    )
                )
            )
            self._runtime._track_background_task(
                asyncio.create_task(
                    self._watch_managed_process(
                        runtime_session.info.session_id, process_id, managed_process
                    )
                )
            )

    def get_managed_process(
        self,
        session_id: str,
        process_id: str = "default",
        *,
        expected_session_generation: str | None = None,
        expected_process_generation: str | None = None,
    ) -> dict:
        runtime_session = self._process_session(session_id, expected_session_generation)
        managed_process = runtime_session.managed_processes.get(process_id)
        if managed_process is None or (
            expected_process_generation is not None
            and managed_process.process_generation != expected_process_generation
        ):
            raise BoxManagedProcessNotFoundError(
                f"session {session_id} has no managed process with process_id={process_id}"
            )
        return self._managed_process_to_dict(session_id, process_id, managed_process)

    async def stop_managed_process(
        self,
        session_id: str,
        process_id: str = "default",
        *,
        expected_session_generation: str | None = None,
        expected_process_generation: str | None = None,
    ) -> None:
        runtime_session = self._process_session(session_id, expected_session_generation)

        # A reconnect may replace the process while this stop waits for the
        # same session lock. A queued stop for an old process must not kill its successor.
        observed = runtime_session.managed_processes.get(process_id)
        async with runtime_session.lock:
            if (
                self._process_session(session_id, expected_session_generation)
                is not runtime_session
            ):
                raise BoxSessionNotFoundError(f"session {session_id} not found")
            current = runtime_session.managed_processes.get(process_id)
            if (
                expected_session_generation is not None and current is not observed
            ) or (
                expected_process_generation is not None
                and (
                    current is None
                    or current.process_generation != expected_process_generation
                )
            ):
                raise BoxManagedProcessNotFoundError(
                    f"managed process {process_id} has been replaced"
                )
            if current is None:
                raise BoxManagedProcessNotFoundError(
                    f"session {session_id} has no managed process with process_id={process_id}"
                )
            # A failed signal or a cancelled wait is not confirmation of exit.
            # Keep the process discoverable and charged until it actually stops.
            await self._terminate_managed_process(current)
            runtime_session.managed_processes.pop(process_id, None)
            self._sync_managed_process_session_index(
                session_id,
                runtime_session,
            )
            runtime_session.info.last_used_at = dt.datetime.now(runtime._UTC)
            self._runtime.logger.info(
                f"LangBot Box managed process stopped: session_id={session_id} process_id={process_id}"
            )

    def _reap_completed_processes(self) -> None:
        """Bound retained diagnostics without one sleeping task per process."""
        now = dt.datetime.now(runtime._UTC)
        deadline = now - dt.timedelta(
            seconds=self._runtime.completed_process_retention_sec
        )
        completed: list[
            tuple[
                dt.datetime, str, runtime._RuntimeSession, str, runtime._ManagedProcess
            ]
        ] = []
        for session_id in tuple(self._runtime._managed_process_session_ids):
            session = self._runtime._sessions.get(session_id)
            if session is None:
                self._runtime._registry.sync_processes(session_id, None)
                continue
            for process_id, managed_process in list(session.managed_processes.items()):
                if managed_process.is_running or managed_process.exited_at is None:
                    continue
                if (
                    self._runtime.completed_process_retention_sec <= 0
                    or managed_process.exited_at <= deadline
                ):
                    if session.managed_processes.get(process_id) is managed_process:
                        session.managed_processes.pop(process_id, None)
                    continue
                completed.append(
                    (
                        managed_process.exited_at,
                        session_id,
                        session,
                        process_id,
                        managed_process,
                    )
                )
            self._sync_managed_process_session_index(session_id, session)

        overflow = len(completed) - max(self._runtime.max_completed_processes, 0)
        if overflow <= 0:
            return
        for _, session_id, session, process_id, managed_process in sorted(
            completed, key=lambda item: item[0]
        )[:overflow]:
            if session.managed_processes.get(process_id) is managed_process:
                session.managed_processes.pop(process_id, None)
                self._sync_managed_process_session_index(
                    session_id,
                    session,
                )

    def _sync_managed_process_session_index(
        self,
        session_id: str,
        runtime_session: runtime._RuntimeSession,
    ) -> None:
        self._runtime._registry.sync_processes(session_id, runtime_session)

    async def _drain_managed_process_stderr(
        self, session_id: str, process_id: str, managed_process: runtime._ManagedProcess
    ) -> None:
        stream = managed_process.process.stderr
        if stream is None:
            return

        log_window_started = runtime.time.monotonic()
        logged_chunks = 0
        suppressed_chunks = 0

        def flush_suppressed() -> None:
            nonlocal suppressed_chunks
            if suppressed_chunks:
                self._runtime.logger.warning(
                    "LangBot Box suppressed managed-process stderr chunks: "
                    f"session_id={session_id} process_id={process_id} "
                    f"suppressed={suppressed_chunks}"
                )
                suppressed_chunks = 0

        try:
            while True:
                chunk = await stream.read(runtime._MANAGED_PROCESS_STDERR_READ_BYTES)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                managed_process.stderr_chunks.append(text)
                managed_process.stderr_total_len += (
                    len(text) + 1
                )  # +1 for '\n' separator
                while (
                    managed_process.stderr_total_len
                    > runtime._MANAGED_PROCESS_STDERR_PREVIEW_LIMIT
                    and managed_process.stderr_chunks
                ):
                    removed = managed_process.stderr_chunks.popleft()
                    managed_process.stderr_total_len -= len(removed) + 1

                now = runtime.time.monotonic()
                if (
                    now - log_window_started
                    >= runtime._MANAGED_PROCESS_STDERR_LOG_WINDOW_SEC
                ):
                    flush_suppressed()
                    log_window_started = now
                    logged_chunks = 0
                if (
                    logged_chunks
                    < runtime._MANAGED_PROCESS_STDERR_LOG_CHUNKS_PER_WINDOW
                ):
                    excerpt = text[: runtime._MANAGED_PROCESS_STDERR_LOG_EXCERPT_CHARS]
                    self._runtime.logger.info(
                        "LangBot Box managed process stderr: "
                        f"session_id={session_id} process_id={process_id} {excerpt}"
                    )
                    logged_chunks += 1
                else:
                    suppressed_chunks += 1
        except Exception as exc:
            self._runtime.logger.warning(
                f"Failed to drain managed process stderr for {session_id}/{process_id}: {exc}"
            )
        finally:
            flush_suppressed()

    async def _watch_managed_process(
        self, session_id: str, process_id: str, managed_process: runtime._ManagedProcess
    ) -> None:
        return_code = await managed_process.process.wait()
        managed_process.exit_code = return_code
        managed_process.exited_at = dt.datetime.now(runtime._UTC)
        runtime_session = self._runtime._sessions.get(session_id)
        if (
            runtime_session is not None
            and runtime_session.managed_processes.get(process_id) is managed_process
        ):
            runtime_session.info.last_used_at = managed_process.exited_at
            self._runtime._schedule_managed_pause(runtime_session)
        self._runtime.logger.info(
            f"LangBot Box managed process exited: session_id={session_id} process_id={process_id} return_code={return_code}"
        )
        # Retention is reaped synchronously from the in-memory registry. This
        # avoids accumulating one five-minute sleeping task for every short-
        # lived process while still preserving bounded exit diagnostics.
        self._reap_completed_processes()

    async def _terminate_managed_process(
        self, managed_process: runtime._ManagedProcess
    ) -> None:
        if not managed_process.is_running:
            return

        process = managed_process.process
        try:
            if process.stdin is not None:
                process.stdin.close()
        except Exception as exc:
            self._runtime.logger.debug(
                "Failed to close managed process stdin: %s", exc, exc_info=True
            )

        try:
            if process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError as exc:
                    self._runtime.logger.debug(
                        "Managed process exited before terminate: %s", exc
                    )
            await await_shielded_bounded_cleanup(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError as exc:
                    self._runtime.logger.debug(
                        "Managed process exited before kill: %s", exc
                    )
            await process.wait()
        finally:
            if process.returncode is not None:
                managed_process.exit_code = process.returncode
                managed_process.exited_at = dt.datetime.now(runtime._UTC)

    def _managed_process_to_dict(
        self, session_id: str, process_id: str, managed_process: runtime._ManagedProcess
    ) -> dict:
        stderr_preview = "\n".join(managed_process.stderr_chunks)
        status = (
            BoxManagedProcessStatus.RUNNING
            if managed_process.is_running
            else BoxManagedProcessStatus.EXITED
        )
        return BoxManagedProcessInfo(
            session_id=session_id,
            process_generation=managed_process.process_generation,
            process_id=process_id,
            status=status,
            command=managed_process.spec.command,
            args=managed_process.spec.args,
            cwd=managed_process.spec.cwd,
            env_keys=sorted(managed_process.spec.env.keys()),
            attached=managed_process.attach_lock.locked(),
            started_at=managed_process.started_at,
            exited_at=managed_process.exited_at,
            exit_code=managed_process.exit_code,
            stderr_preview=stderr_preview,
        ).model_dump(mode="json")
