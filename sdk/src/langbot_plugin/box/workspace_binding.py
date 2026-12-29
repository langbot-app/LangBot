"""Resources owned between a session start attempt and confirmed teardown."""

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import TYPE_CHECKING

from langbot_plugin.entities.io.context import ActionContext

from .backend import BaseSandboxBackend, VolumeSandboxBackend
from . import managed_files
from .errors import BoxValidationError
from .models import BoxHostMountMode, BoxSessionInfo, BoxSpec
from .start_recovery import FailedStartAttempt
from .tenancy import box_namespace, logical_session_id
from .workspace_storage import (
    DurableWorkspace,
    durable_owner,
)

if TYPE_CHECKING:
    from .runtime import BoxRuntime, _RuntimeSession


@dataclass(slots=True)
class SessionWorkspace:
    """Track partial acquisition too. A failed mount can still own a writer lock."""

    volume: DurableWorkspace | None = None
    owned_workspace: tuple[str, int, int] | None = None

    @staticmethod
    def managed_checkpoints(runtime: BoxRuntime) -> bool:
        """Only the admission-controlled file pool can outlive managed compute."""
        return bool(
            os.name == "posix"
            and os.geteuid() in (0, managed_files.WORKSPACE_UID)
            and runtime._managed_files
            and runtime._managed_policy.uses_file_pool
            and runtime._can_cleanup_orphans
            and runtime.managed_turn_release
            and runtime._box_config.get("assistant_workspace_checkpoints") is True
        )

    @staticmethod
    def require_managed_project(runtime: BoxRuntime, spec, context: ActionContext):
        """Bind checkpoint access to the reserved platform-funded assistant only."""
        if not (
            SessionWorkspace.managed_checkpoints(runtime)
            and spec.backend == runtime.admission_policy.required_backend
            and runtime._public_assistant_scope(context, spec.session_id, spec)
            and not spec.durable_workspace
        ):
            raise BoxValidationError("Managed assistant checkpoints are unavailable")

    @staticmethod
    def managed_mount(
        runtime: BoxRuntime, backend, spec: BoxSpec, context: ActionContext
    ):
        """Bind only after the provider has journaled its attempt to become a writer."""
        pool = runtime._managed_files
        if pool is None or not backend.managed_lifecycle.uses_file_pool:
            return None
        scope = box_namespace(context)
        session = logical_session_id(context, spec.session_id)
        runtime._checkpoint_plans.pop(durable_owner(context, session), None)

        def attach(owner):
            return pool.acquire(
                scope,
                session,
                owner,
                runtime.file_ttl,
                runtime.workspace_disk_mb,
                runtime.node_disk_mb,
                require_existing=spec.require_workspace_files,
            )

        return attach

    @staticmethod
    def has_file_lease(runtime: BoxRuntime, session: _RuntimeSession | None) -> bool:
        """A managed backend alone does not imply that this session owns a pool slot."""
        return bool(
            session
            and session.recovery_owner
            and runtime._managed_files
            and session.backend
            and session.backend.managed_lifecycle.uses_file_pool
        )

    async def prepare(
        self,
        runtime: BoxRuntime,
        backend: BaseSandboxBackend,
        spec: BoxSpec,
        backend_spec: BoxSpec,
        context: ActionContext | None,
    ) -> BoxSpec:
        name = spec.durable_workspace
        if name and isinstance(backend, VolumeSandboxBackend):
            self.volume = runtime._durable_volume(context, name)
            backend.require_volume(self.volume)
            return backend_spec
        if not backend.uses_runtime_directory:
            return backend_spec
        if spec.host_path_mode == BoxHostMountMode.NONE:
            raise BoxValidationError("Network workspace mount cannot be disabled")
        if name:
            self.volume = runtime._durable_volume(context, name)
            runtime._checkpoint_plans.pop(runtime._durable_owner(context, name), None)
            self.owned_workspace = await runtime._artifact_work(
                self.volume.acquire,
                spec.workspace_quota_mb,
                runtime.max_workspace_entries,
            )
            if self.owned_workspace is None:
                raise BoxValidationError("Local backend requires a workspace directory")
        else:
            self.owned_workspace = runtime._allocate_network_workspace(
                context, spec.session_id
            )
        bound = backend_spec.model_copy(update={"host_path": self.owned_workspace[0]})
        if self.volume is not None:
            self.volume.prepare_bind(bound, self.owned_workspace[1:])
        return bound

    async def start_durable(
        self,
        runtime: BoxRuntime,
        backend: BaseSandboxBackend,
        spec: BoxSpec,
        context: ActionContext,
    ) -> BoxSessionInfo:
        if isinstance(backend, VolumeSandboxBackend):
            if self.volume is None:
                raise BoxValidationError("Durable volume was not prepared")
            return await backend.start_volume_session(
                spec, self.volume, runtime.max_workspace_entries
            )
        return await backend.start_durable_session(
            spec, runtime._durable_owner(context, spec.durable_workspace)
        )

    async def failed_start(
        self,
        runtime: BoxRuntime,
        backend: BaseSandboxBackend,
        spec: BoxSpec,
        backend_spec: BoxSpec | None,
        workspace_key: tuple[str, str] | None,
        exc: BaseException,
        placement_generation: int | None,
    ) -> FailedStartAttempt | None:
        """Return evidence for the reaper while the session slot is still held."""
        pending = backend_spec is not None and backend_spec._workspace_start_pending
        # A pending Docker launch may outlive this task and still publish a
        # writer. Keep its lease until the reaper confirms it never ran or stopped.
        retained = (
            self.volume
            if self.volume is not None and self.volume.retain_start_handle
            else None
        )
        retain = not spec.durable_workspace or (retained is not None and pending)
        if self.volume is not None and not retain:
            try:
                await runtime._artifact_work(self.volume.close, not pending)
            except Exception:
                if retained is None or self.owned_workspace is None:
                    raise
                retain = True
                runtime.event_counts.add("box.failed_start.cleanup_error")
                runtime.logger.warning(
                    "Failed to release durable workspace after startup", exc_info=True
                )
        if not retain or self.owned_workspace is None or backend_spec is None:
            return None
        return FailedStartAttempt(
            session_id=spec.session_id,
            backend=backend,
            workspace_key=workspace_key,
            placement_generation=placement_generation,
            owned_workspace=self.owned_workspace,
            volume=retained,
            backend_session_id=backend_spec._start_backend_session_id,
            container_name=backend_spec._start_container_name,
            session_dir=backend_spec._start_session_dir,
            workspace_start_pending=pending,
            start_resolved=backend_spec._start_resolved,
            last_error=type(exc).__name__,
        )

    @staticmethod
    async def release(
        runtime: BoxRuntime, session: _RuntimeSession, backend: BaseSandboxBackend
    ) -> None:
        """Called after confirmed backend stop, under the session and volume locks."""
        if session.info._durable_purge and session.volume and session.volume.owns_reset:
            # The provider owns this mount. Never apply guest-directory removal to it.
            await runtime._artifact_work(session.volume.discard)
            session.owned_workspace = None
            return
        if session.owned_workspace is not None and (
            session.info.durable_workspace is None or session.info._durable_purge
        ):
            await runtime._mount_usage(session)
            await backend.remove_owned_workspace(session.info, session.owned_workspace)
            # Purge succeeded. An unmount retry must not re-read a deleted tree.
            session.owned_workspace = None
        if session.volume is not None:
            await runtime._artifact_work(session.volume.close)
