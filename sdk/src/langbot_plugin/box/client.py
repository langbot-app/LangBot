"""BoxRuntimeClient abstraction for Box Runtime access."""

from __future__ import annotations

import abc
import asyncio
import hashlib
import uuid
import logging
import time
from typing import Any

from langbot_plugin.runtime.io.handler import (
    BOX_FILE_CHUNK_LENGTH,
    BOX_FILE_CHUNK_MAX_LENGTH,
    Handler,
)
from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.entities.io.errors import (
    ActionCallError,
    ActionCallTimeoutError,
    ConnectionClosedError,
)

from .actions import LangBotToBoxAction

# Public request contract. Backend adapters stay private to the Runtime.
from .file_operations import (
    FILE_MUTATIONS,
    FileRequest,
    parse_request as parse_file_request,
    READ_MAX_BYTES as FILE_READ_MAX_BYTES,
)
from .file_batches import (
    Batch,
    DeleteMatchingFiles,
    DiscardSnapshot,
    EnsureOutbox,
    SnapshotFiles,
    guest_spec,
)
from .file_rpc import checked_record, encode_request, operation_result
from .protocol import (
    BOX_PROTOCOL_VERSION,
    CAP_FILE_CHUNK_256K,
    CAP_FILE_CHUNK_BINARY,
    CAP_MANAGED_TURN_RELEASE,
    CAP_MANAGED_TURN_LEASE,
    CAP_MANAGED_PROCESS_GENERATION,
    CAP_MANAGED_PROCESS_RECEIPT,
    CAP_CONDITIONAL_DELETE,
    CAP_FILE_BATCH,
    CAP_FILE_OPERATION,
    CAP_RUN_OUTBOX,
    MIN_BOX_PROTOCOL_VERSION,
    NETWORK_WORKSPACE_REQUIREMENTS,
    parse_init_negotiation,
)
from .workspace_storage import workspace_profiles, workspace_provider
from .workspace_operations import (
    FILE_ACTIONS as WORKSPACE_FILE_ACTIONS,
    FILE_LIMIT as WORKSPACE_FILE_LIMIT,
    WorkspaceOperation,
    validate_receipt as validate_workspace_receipt,
)
from .error_codec import decode_box_error, legacy_error_type
from .async_utils import wait_shielded_completion
from .errors import (
    BoxArtifactNotPreparedError,
    BoxExecutionOutcomeUnknownError,
    BoxError,
    BoxRuntimeCompatibilityError,
    BoxRuntimeUnavailableError,
)
from .models import (
    BoxArtifactDescriptor,
    BoxExecutionResult,
    BoxFileOperationResult,
    BoxExecutionStatus,
    BoxManagedProcessInfo,
    BoxManagedProcessSpec,
    BoxSpec,
    E2BConnectionConfig,
    SandboxAdmissionGrant,
    SandboxAdmissionRevocation,
)


__all__ = [
    "ActionRPCBoxClient",
    "workspace_profiles",
    "WorkspaceOperation",
    "WORKSPACE_FILE_ACTIONS",
    "WORKSPACE_FILE_LIMIT",
    "BoxRuntimeClient",
    "FileRequest",
    "Batch",
    "DeleteMatchingFiles",
    "DiscardSnapshot",
    "SnapshotFiles",
    "FILE_MUTATIONS",
    "FILE_READ_MAX_BYTES",
    "parse_file_request",
]


class BoxRuntimeClient(abc.ABC):
    """Abstract interface that BoxService uses to talk to a Box Runtime."""

    protocol_version: int = MIN_BOX_PROTOCOL_VERSION
    capabilities: frozenset[str] = frozenset()

    @abc.abstractmethod
    async def initialize(self) -> None: ...

    @abc.abstractmethod
    async def execute(
        self,
        spec: BoxSpec,
        action_context: ActionContext | None = None,
        *,
        timeout: float | None = None,
    ) -> BoxExecutionResult: ...

    @abc.abstractmethod
    async def execute_file_operation(
        self,
        spec: BoxSpec,
        request: FileRequest | Batch,
        *,
        action_context: ActionContext,
    ) -> BoxFileOperationResult: ...

    @abc.abstractmethod
    async def shutdown(self) -> None: ...

    @abc.abstractmethod
    async def get_status(self, action_context: ActionContext | None = None) -> dict: ...

    @abc.abstractmethod
    async def get_sessions(
        self, action_context: ActionContext | None = None
    ) -> list[dict]: ...

    @abc.abstractmethod
    async def get_backend_info(self) -> dict: ...

    async def finalize_usage(self) -> None:
        raise NotImplementedError

    async def peek_usage_records(self, limit: int = 200, offset: int = 0) -> list[dict]:
        raise NotImplementedError

    async def ack_usage_records(self, event_ids: list[str]) -> int:
        raise NotImplementedError

    async def get_backends(
        self,
        *,
        refresh: bool = False,
        e2b_config: E2BConnectionConfig | None = None,
        validate_e2b_template: bool = False,
        workspace_uuid: str | None = None,
    ) -> list[dict]:
        raise NotImplementedError(
            "Workspace backend selection requires an updated Box Runtime"
        )

    async def get_storage_analysis(
        self, action_context: ActionContext | None = None
    ) -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    async def delete_session(
        self, session_id: str, action_context: ActionContext | None = None
    ) -> None: ...

    async def delete_session_generation(
        self, session_id: str, generation: str, *, action_context: ActionContext
    ) -> None:
        raise BoxRuntimeCompatibilityError(
            "Conditional session deletion is unavailable"
        )

    @abc.abstractmethod
    async def create_session(
        self, spec: BoxSpec, action_context: ActionContext | None = None
    ) -> dict: ...

    @abc.abstractmethod
    async def start_managed_process(
        self,
        session_id: str,
        spec: BoxManagedProcessSpec,
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
        require_process_absent: bool = False,
    ) -> BoxManagedProcessInfo: ...

    @abc.abstractmethod
    async def get_managed_process(
        self,
        session_id: str,
        process_id: str = "default",
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
        expected_process_generation: str | None = None,
    ) -> BoxManagedProcessInfo: ...

    @abc.abstractmethod
    async def stop_managed_process(
        self,
        session_id: str,
        process_id: str = "default",
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
        expected_process_generation: str | None = None,
    ) -> None: ...

    @abc.abstractmethod
    async def get_session(
        self, session_id: str, action_context: ActionContext | None = None
    ) -> dict: ...

    @abc.abstractmethod
    async def init(self, config: dict) -> None: ...

    async def upload_file(
        self,
        session_id: str,
        path: str,
        content: bytes,
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
    ) -> dict:
        raise NotImplementedError

    async def download_file(
        self,
        session_id: str,
        path: str,
        action_context: ActionContext | None = None,
        *,
        directory_archive: bool = False,
        expected_session_generation: str | None = None,
    ) -> bytes:
        raise NotImplementedError

    async def cleanup_run_files(
        self,
        session_id: str,
        io_scope: str,
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
    ) -> dict:
        raise NotImplementedError

    async def prepare_artifact(
        self,
        descriptor: BoxArtifactDescriptor,
        content: bytes | None = None,
        action_context: ActionContext | None = None,
    ) -> dict:
        raise NotImplementedError

    async def upsert_sandbox_admission_grant(
        self, grant: SandboxAdmissionGrant
    ) -> dict:
        raise NotImplementedError

    async def revoke_sandbox_admission_grant(
        self, revocation: SandboxAdmissionRevocation
    ) -> dict:
        raise NotImplementedError


def _translate_action_error(exc: Exception) -> BoxError:
    """Convert an ActionCallError or legacy prefix message back into a BoxError subclass."""
    message = str(exc)
    if (
        isinstance(exc, ActionCallError)
        and isinstance(exc.data, dict)
        and "box_error" in exc.data
    ):
        return decode_box_error(exc.data["box_error"], message)
    cls = legacy_error_type(message)
    if cls is BoxArtifactNotPreparedError and not isinstance(exc, ActionCallError):
        return BoxError(message)
    return cls(message)


_RPC_FLOOR_SEC = 300.0
_STARTUP_BUDGET_SEC = 90.0
_CLEANUP_BUDGET_SEC = 30.0


def _exec_rpc_timeout(spec: BoxSpec, override: float | None) -> float:
    if override is not None:
        return override
    return max(
        _RPC_FLOOR_SEC,
        float(spec.timeout_sec) + _STARTUP_BUDGET_SEC + _CLEANUP_BUDGET_SEC,
    )


class ActionRPCBoxClient(BoxRuntimeClient):
    """Client that talks to BoxRuntime via the action RPC protocol."""

    supports_managed_process_generation = True
    supports_managed_process_receipt = True
    supports_workspace_operations = True
    supports_juicefs_workspace = True
    supports_workspace_probes = True

    def __init__(self, logger: logging.Logger):
        self._logger = logger
        self._handler: Handler | None = None
        self._reset_negotiation()

    def _reset_negotiation(self) -> None:
        self.protocol_version = MIN_BOX_PROTOCOL_VERSION
        self.capabilities = frozenset()

    @property
    def handler(self) -> Handler:
        if self._handler is None:
            raise BoxRuntimeUnavailableError("box runtime not connected")
        return self._handler

    def set_handler(self, handler: Handler | None) -> None:
        self._handler = handler
        self._reset_negotiation()

    async def _call(
        self,
        action: LangBotToBoxAction,
        data: dict[str, Any],
        timeout: float = 15.0,
        action_context: ActionContext | None = None,
    ) -> dict[str, Any]:
        if action in {
            LangBotToBoxAction.EXEC,
            LangBotToBoxAction.CREATE_SESSION,
        }:
            data = {
                key: value
                for key, value in data.items()
                if key != "artifact_mounts" or value
            }
        try:
            rpc_started = time.perf_counter()
            result = await self.handler.call_action(
                action,
                data,
                timeout=timeout,
                action_context=action_context,
                cancel_peer_on_cancel=action
                in {
                    LangBotToBoxAction.EXEC,
                    LangBotToBoxAction.FILE_OPERATION,
                    LangBotToBoxAction.UPLOAD_FILE,
                    LangBotToBoxAction.DOWNLOAD_FILE,
                    LangBotToBoxAction.PREPARE_ARTIFACT,
                },
            )
            if action == LangBotToBoxAction.EXEC:
                self._logger.info(
                    "box_rpc_timing action=EXEC "
                    f"session_id={data.get('session_id', '')} "
                    f"rpc_ms={(time.perf_counter() - rpc_started) * 1000:.3f}"
                )
            return result
        except BoxError:
            raise
        except (
            ActionCallTimeoutError,
            ConnectionClosedError,
            OSError,
            asyncio.TimeoutError,
        ) as exc:
            if action in {
                LangBotToBoxAction.EXEC,
                LangBotToBoxAction.FILE_OPERATION,
                LangBotToBoxAction.CREATE_SESSION,
                LangBotToBoxAction.START_MANAGED_PROCESS,
                LangBotToBoxAction.WORKSPACE_OPERATION,
            }:
                raise BoxExecutionOutcomeUnknownError(str(exc)) from exc
            raise _translate_action_error(exc) from exc
        except Exception as exc:
            raise _translate_action_error(exc) from exc

    async def initialize(self) -> None:
        try:
            await self._call(LangBotToBoxAction.HEALTH, {})
            self._logger.info("LangBot Box runtime connected via action RPC.")
        except Exception as exc:
            raise BoxRuntimeUnavailableError(f"box runtime unavailable: {exc}") from exc

    async def execute(
        self,
        spec: BoxSpec,
        action_context: ActionContext | None = None,
        *,
        timeout: float | None = None,
    ) -> BoxExecutionResult:
        data = await self._call(
            LangBotToBoxAction.EXEC,
            spec.model_dump(mode="json"),
            timeout=_exec_rpc_timeout(spec, timeout),
            action_context=action_context,
        )
        return BoxExecutionResult(
            session_id=data["session_id"],
            backend_name=data["backend_name"],
            status=BoxExecutionStatus(data["status"]),
            exit_code=data.get("exit_code"),
            stdout=data.get("stdout", ""),
            stderr=data.get("stderr", ""),
            duration_ms=data["duration_ms"],
        )

    async def execute_file_operation(
        self,
        spec: BoxSpec,
        request: FileRequest | Batch,
        *,
        action_context: ActionContext,
    ) -> BoxFileOperationResult:
        if isinstance(request, Batch) and (
            CAP_FILE_BATCH not in self.capabilities
            or isinstance(request, EnsureOutbox)
            and CAP_RUN_OUTBOX not in self.capabilities
        ):
            # Select legacy EXEC before dispatch only. Never replay a failed
            # batch against an older protocol or a replacement generation.
            result = await self.execute(
                guest_spec(spec, request), action_context=action_context
            )
            if result.session_id != spec.session_id:
                raise BoxExecutionOutcomeUnknownError("Wrong Box file batch session")
            return operation_result(request, result)
        payload = encode_request(spec, request)
        if CAP_FILE_OPERATION not in self.capabilities:
            raise BoxRuntimeCompatibilityError("Typed file operations are unavailable")
        data = await self._call(
            LangBotToBoxAction.FILE_OPERATION,
            payload,
            timeout=_exec_rpc_timeout(spec, None),
            action_context=action_context,
        )
        try:
            result = BoxFileOperationResult.model_validate(data)
            if result.session_id != spec.session_id:
                raise ValueError("Wrong file operation session")
        except ValueError as exc:
            raise BoxExecutionOutcomeUnknownError(
                "Invalid Box file operation response"
            ) from exc
        if result.ok:
            result.file_result = checked_record(request, result.file_result)
        return result

    async def _cleanup_file_transfer(self, file_key, action_context, *, local):
        async def cleanup():
            if local:
                await self.handler.delete_local_file(
                    file_key, action_context=action_context
                )
            else:
                await self._call(
                    LangBotToBoxAction.DELETE_FILE_TRANSFER,
                    {"file_key": file_key},
                    action_context=action_context,
                )

        task = asyncio.create_task(cleanup())
        interrupted = await wait_shielded_completion(task)
        if not task.cancelled() and task.exception() is not None:
            self._logger.warning(
                "Box file transfer cleanup failed",
                exc_info=task.exception(),
            )
        if interrupted is not None:
            raise interrupted

    async def upload_file(
        self,
        session_id: str,
        path: str,
        content: bytes,
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
    ) -> dict:
        """Publish a complete file; retrying identical bytes is safe."""
        if action_context is None:
            raise ValueError("Box file transfer requires a trusted Workspace context")
        if not isinstance(content, bytes):
            raise ValueError("Box upload content must be bytes")
        file_key = "ft1_" + uuid.uuid4().hex + uuid.uuid4().hex
        try:
            await self.handler.send_file(
                content,
                "",
                action_context=action_context,
                file_key=file_key,
            )
            return await self._call(
                LangBotToBoxAction.UPLOAD_FILE,
                {
                    "session_id": session_id,
                    **(
                        {"expected_session_generation": expected_session_generation}
                        if expected_session_generation is not None
                        else {}
                    ),
                    "path": path,
                    "file_key": file_key,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                },
                timeout=120.0
                if CAP_MANAGED_TURN_RELEASE in self.capabilities
                else 60.0,
                action_context=action_context,
            )
        except Exception as exc:
            raise _translate_action_error(exc) from exc
        finally:
            await self._cleanup_file_transfer(file_key, action_context, local=False)

    async def download_file(
        self,
        session_id: str,
        path: str,
        action_context: ActionContext | None = None,
        *,
        directory_archive: bool = False,
        expected_session_generation: str | None = None,
    ) -> bytes:
        """Read one complete file and verify its transfer receipt."""
        if action_context is None:
            raise ValueError("Box file transfer requires a trusted Workspace context")
        file_key = "ft1_" + uuid.uuid4().hex + uuid.uuid4().hex
        try:
            result = await self._call(
                LangBotToBoxAction.DOWNLOAD_FILE,
                {
                    "session_id": session_id,
                    **(
                        {"expected_session_generation": expected_session_generation}
                        if expected_session_generation is not None
                        else {}
                    ),
                    "path": path,
                    "file_key": file_key,
                    **({"directory_archive": True} if directory_archive else {}),
                },
                timeout=120.0
                if CAP_MANAGED_TURN_RELEASE in self.capabilities
                else 60.0,
                action_context=action_context,
            )
            content = await self.handler.read_local_file(
                file_key, action_context=action_context
            )
            if (
                result.get("file_key") != file_key
                or result.get("size") != len(content)
                or result.get("sha256") != hashlib.sha256(content).hexdigest()
            ):
                raise BoxError("Box download receipt does not match its content")
            return content
        finally:
            await self._cleanup_file_transfer(file_key, action_context, local=True)

    async def prepare_artifact(
        self,
        descriptor: BoxArtifactDescriptor,
        content: bytes | None = None,
        action_context: ActionContext | None = None,
    ) -> dict:
        """Probe a scoped cache and transfer a complete archive only on a miss."""
        if action_context is None:
            raise ValueError(
                "Artifact preparation requires a trusted Workspace context"
            )
        descriptor = BoxArtifactDescriptor.model_validate(descriptor)
        payload = {"descriptor": descriptor.model_dump(mode="json")}
        ready = await self._call(
            LangBotToBoxAction.PREPARE_ARTIFACT,
            payload,
            timeout=60.0,
            action_context=action_context,
        )
        if ready.get("ready") or content is None:
            return ready
        if (
            not isinstance(content, bytes)
            or len(content) != descriptor.archive_size
            or hashlib.sha256(content).hexdigest() != descriptor.archive_sha256
        ):
            raise ValueError("Artifact archive does not match its descriptor")
        file_key = "ft1_" + uuid.uuid4().hex + uuid.uuid4().hex
        try:
            await self.handler.send_file(
                content, "", action_context=action_context, file_key=file_key
            )
            return await self._call(
                LangBotToBoxAction.PREPARE_ARTIFACT,
                {**payload, "file_key": file_key},
                timeout=120.0,
                action_context=action_context,
            )
        finally:
            await self._cleanup_file_transfer(file_key, action_context, local=False)

    async def shutdown(self) -> None:
        if self._handler is not None:
            try:
                await self._call(LangBotToBoxAction.SHUTDOWN, {})
            except Exception as exc:
                self._logger.debug(
                    "Box runtime shutdown action failed during cleanup: %s",
                    exc,
                    exc_info=True,
                )
            self._handler = None

    async def get_status(self, action_context: ActionContext | None = None) -> dict:
        return await self._call(
            LangBotToBoxAction.STATUS, {}, action_context=action_context
        )

    async def get_sessions(
        self, action_context: ActionContext | None = None
    ) -> list[dict]:
        data = await self._call(
            LangBotToBoxAction.GET_SESSIONS, {}, action_context=action_context
        )
        return data["sessions"]

    async def get_session(
        self, session_id: str, action_context: ActionContext | None = None
    ) -> dict:
        return await self._call(
            LangBotToBoxAction.GET_SESSION,
            {"session_id": session_id},
            action_context=action_context,
        )

    async def get_backend_info(self) -> dict:
        return await self._call(LangBotToBoxAction.GET_BACKEND_INFO, {})

    async def get_backends(
        self,
        *,
        refresh: bool = False,
        e2b_config: E2BConnectionConfig | None = None,
        validate_e2b_template: bool = False,
        workspace_uuid: str | None = None,
    ) -> list[dict]:
        payload = {"refresh": refresh}
        if workspace_uuid:
            payload["workspace_uuid"] = workspace_uuid
        if validate_e2b_template:
            payload.update(validate_e2b_template=True)
        if e2b_config is not None:
            payload["e2b_config"] = e2b_config.model_dump()
        return (
            await self._call(
                LangBotToBoxAction.GET_BACKENDS,
                payload,
                timeout=60 if validate_e2b_template else 30,
            )
        )["backends"]

    async def get_storage_analysis(
        self, action_context: ActionContext | None = None
    ) -> dict:
        return await self._call(
            LangBotToBoxAction.GET_STORAGE_ANALYSIS,
            {},
            timeout=60.0,
            action_context=action_context,
        )

    async def delete_session(
        self, session_id: str, action_context: ActionContext | None = None
    ) -> None:
        await self._call(
            LangBotToBoxAction.DELETE_SESSION,
            {"session_id": session_id},
            timeout=30.0,
            action_context=action_context,
        )

    async def delete_session_generation(
        self, session_id: str, generation: str, *, action_context: ActionContext
    ) -> None:
        # A legacy DELETE_SESSION ignores extra fields. Never send it as fallback.
        if CAP_CONDITIONAL_DELETE not in self.capabilities:
            raise BoxRuntimeCompatibilityError(
                "Conditional session deletion is unavailable"
            )
        await self._call(
            LangBotToBoxAction.DELETE_SESSION_GENERATION,
            {"session_id": session_id, "expected_session_generation": generation},
            timeout=30.0,
            action_context=action_context,
        )

    async def renew_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
        *,
        managed_turn_lease_sec: int,
    ) -> bool:
        if CAP_MANAGED_TURN_LEASE not in self.capabilities:
            raise BoxRuntimeCompatibilityError("Turn renewal is unavailable")
        result = await self._call(
            LangBotToBoxAction.RENEW_MANAGED_TURN,
            {
                "session_id": session_id,
                "session_generation": generation,
                "turn_id": turn_id,
                "managed_turn_lease_sec": managed_turn_lease_sec,
            },
            timeout=10.0,
            action_context=action_context,
        )
        return result["renewed"] is True

    async def retain_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
        *,
        managed_turn_lease_sec: int | None = None,
    ) -> bool:
        ttl = {}
        if (
            managed_turn_lease_sec is not None
            and CAP_MANAGED_TURN_LEASE in self.capabilities
        ):
            ttl["managed_turn_lease_sec"] = managed_turn_lease_sec
        result = await self._call(
            LangBotToBoxAction.RETAIN_MANAGED_TURN,
            {
                **ttl,
                "session_id": session_id,
                "session_generation": generation,
                "turn_id": turn_id,
            },
            timeout=10.0,
            action_context=action_context,
        )
        return result["retained"]

    async def finish_managed_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
    ) -> bool:
        result = await self._call(
            LangBotToBoxAction.FINISH_MANAGED_TURN,
            {
                "session_id": session_id,
                "session_generation": generation,
                "turn_id": turn_id,
            },
            timeout=10.0,
            action_context=action_context,
        )
        return result["released"]

    async def finish_durable_turn(
        self,
        session_id: str,
        generation: str,
        turn_id: str,
        action_context: ActionContext,
    ) -> bool:
        result = await self._call(
            LangBotToBoxAction.FINISH_DURABLE_TURN,
            {
                "session_id": session_id,
                "session_generation": generation,
                "turn_id": turn_id,
            },
            timeout=30.0,
            action_context=action_context,
        )
        return result["suspended"]

    async def delete_durable_workspace(
        self,
        spec: BoxSpec,
        action_context: ActionContext | None = None,
        *,
        only_if_asleep=False,
    ) -> bool:
        payload = spec.model_dump(mode="json")
        if only_if_asleep:
            payload["only_if_asleep"] = True
        result = await self._call(
            LangBotToBoxAction.DELETE_DURABLE_WORKSPACE,
            payload,
            timeout=180.0,
            action_context=action_context,
        )
        return result.get("deleted", True)

    async def workspace_operation(
        self, spec: BoxSpec, action_context: ActionContext, operation
    ) -> dict:
        from .workspace_operations import NativeWorkspaceRequest

        if "workspace_operations" not in self.capabilities:
            raise BoxRuntimeCompatibilityError(
                "Box Runtime does not support native workspace operations"
            )
        request = NativeWorkspaceRequest(spec=spec, operation=operation)
        receipt = await self._call(
            LangBotToBoxAction.WORKSPACE_OPERATION,
            request.model_dump(mode="json", exclude_none=True),
            timeout=180.0,
            action_context=action_context,
        )
        if (
            not isinstance(receipt, dict)
            or not isinstance(receipt.get("result"), dict)
            or receipt.get("action") != request.operation.action
        ):
            raise BoxExecutionOutcomeUnknownError("Invalid workspace operation receipt")
        validate_workspace_receipt(request.operation, receipt["result"])
        return receipt["result"]

    async def workspace_checkpoint(
        self,
        spec: BoxSpec,
        action_context: ActionContext,
        *,
        known=(),
        archive=None,
        identity=False,
        attempt="",
        first=True,
        last=True,
        abort=False,
        verify=False,
        replace_digest=None,
    ):
        file_key = "ft1_" + uuid.uuid4().hex + uuid.uuid4().hex
        restore = archive is not None
        if identity or abort:
            receipt = await self._call(
                LangBotToBoxAction.WORKSPACE_CHECKPOINT,
                {
                    "spec": spec.model_dump(mode="json"),
                    "restore": False,
                    "identity": identity,
                    "abort": abort,
                    "attempt": attempt,
                    "known": [],
                    "file_key": file_key,
                },
                action_context=action_context,
            )
            return receipt["writer"], receipt["limit"]
        try:
            if restore:
                await self.handler.send_file(
                    archive, "", action_context=action_context, file_key=file_key
                )
            receipt = await self._call(
                LangBotToBoxAction.WORKSPACE_CHECKPOINT,
                {
                    "spec": spec.model_dump(mode="json"),
                    "known": list(known),
                    "restore": restore,
                    **({"verify": True} if verify else {}),
                    **(
                        {"replace_digest": replace_digest}
                        if replace_digest is not None
                        else {}
                    ),
                    "attempt": attempt,
                    "first": first,
                    "last": last,
                    "file_key": file_key,
                },
                action_context=action_context,
                timeout=180.0,
            )
            if not restore:
                archive = await self.handler.read_local_file(
                    file_key, action_context=action_context
                )
            if receipt.get("sha256") != hashlib.sha256(archive).hexdigest():
                raise BoxError(
                    "Workspace checkpoint transfer failed integrity verification"
                )
            return receipt["writer"], archive
        finally:
            await self._cleanup_file_transfer(
                file_key, action_context, local=not restore
            )

    async def managed_assistant_files(
        self, action_context: ActionContext, *, reset=False
    ) -> dict:
        return await self._call(
            LangBotToBoxAction.MANAGED_ASSISTANT_FILES,
            {"reset": reset},
            timeout=180.0,
            action_context=action_context,
        )

    async def get_durable_workspace(
        self, name: str, action_context: ActionContext | None = None
    ) -> dict:
        return await self._call(
            LangBotToBoxAction.GET_DURABLE_WORKSPACE,
            {"name": name},
            timeout=30.0,
            action_context=action_context,
        )

    async def create_session(
        self,
        spec: BoxSpec,
        action_context: ActionContext | None = None,
        *,
        managed_turn_lease_sec: int | None = None,
    ) -> dict:
        data = spec.model_dump(mode="json")
        if spec.recover_from_generation is not None:
            data["recover_from_generation"] = spec.recover_from_generation
        # Older peers reject unknown spec fields; only an opted-in create carries this ID.
        if spec.managed_turn_id and CAP_MANAGED_TURN_RELEASE in self.capabilities:
            data["managed_turn_id"] = spec.managed_turn_id
            if (
                managed_turn_lease_sec is not None
                and CAP_MANAGED_TURN_LEASE in self.capabilities
            ):
                data["managed_turn_lease_sec"] = managed_turn_lease_sec
        if spec.durable_turn_id:
            data["durable_turn_id"] = spec.durable_turn_id
        return await self._call(
            LangBotToBoxAction.CREATE_SESSION,
            data,
            # Cold image pulls and admission waits can outlast container startup.
            timeout=_RPC_FLOOR_SEC,
            action_context=action_context,
        )

    def _process_guard(
        self,
        generation: str | None,
        process: str | None = None,
        *,
        require_process_absent: bool = False,
    ) -> dict[str, str | bool]:
        options: dict[str, str | bool] = {}
        if process is not None or require_process_absent:
            if not generation or CAP_MANAGED_PROCESS_RECEIPT not in self.capabilities:
                raise BoxRuntimeCompatibilityError(
                    "Managed process receipt unavailable"
                )
            if process is not None:
                options["expected_process_generation"] = process
            if require_process_absent:
                options["require_process_absent"] = True
        if generation is not None:
            if CAP_MANAGED_PROCESS_GENERATION not in self.capabilities:
                raise BoxRuntimeCompatibilityError(
                    "Managed process session generation unavailable"
                )
            options["expected_session_generation"] = generation
        return options

    async def start_managed_process(
        self,
        session_id: str,
        spec: BoxManagedProcessSpec,
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
        require_process_absent: bool = False,
    ) -> BoxManagedProcessInfo:
        data = await self._call(
            LangBotToBoxAction.START_MANAGED_PROCESS,
            {
                "session_id": session_id,
                "spec": spec.model_dump(mode="json"),
                **self._process_guard(
                    expected_session_generation,
                    require_process_absent=require_process_absent,
                ),
            },
            # Starting a managed process can involve a cold dependency bootstrap
            # (e.g. `uvx <pkg>` downloading the package + interpreter on first
            # run), which easily exceeds the default 15s action timeout and
            # caused stdio MCP servers to be torn down mid-install. Give it
            # headroom so the first launch can complete.
            timeout=30.0,
            action_context=action_context,
        )
        return BoxManagedProcessInfo.model_validate(data)

    async def get_managed_process(
        self,
        session_id: str,
        process_id: str = "default",
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
        expected_process_generation: str | None = None,
    ) -> BoxManagedProcessInfo:
        data = await self._call(
            LangBotToBoxAction.GET_MANAGED_PROCESS,
            {
                "session_id": session_id,
                "process_id": process_id,
                **self._process_guard(
                    expected_session_generation, expected_process_generation
                ),
            },
            action_context=action_context,
        )
        return BoxManagedProcessInfo.model_validate(data)

    async def stop_managed_process(
        self,
        session_id: str,
        process_id: str = "default",
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
        expected_process_generation: str | None = None,
    ) -> None:
        await self._call(
            LangBotToBoxAction.STOP_MANAGED_PROCESS,
            {
                "session_id": session_id,
                "process_id": process_id,
                **self._process_guard(
                    expected_session_generation, expected_process_generation
                ),
            },
            timeout=30.0,
            action_context=action_context,
        )

    def get_managed_process_websocket_url(
        self,
        session_id: str,
        ws_relay_base_url: str,
        process_id: str = "default",
        action_context: ActionContext | None = None,
    ) -> str:
        if action_context is not None:
            from .tenancy import namespace_session_id

            session_id = namespace_session_id(action_context, session_id)
        base = ws_relay_base_url
        if base.startswith("https://"):
            scheme = "wss://"
            suffix = base[len("https://") :]
        elif base.startswith("http://"):
            scheme = "ws://"
            suffix = base[len("http://") :]
        else:
            scheme = "ws://"
            suffix = base
        return (
            f"{scheme}{suffix}/v1/sessions/{session_id}/managed-process/{process_id}/ws"
        )

    async def init(self, config: dict) -> None:
        self._reset_negotiation()
        provider = workspace_provider(config)
        handler = self.handler
        prepare_chunks = getattr(handler, "_prepare_box_file_chunks", None)
        configure_chunks = getattr(self.handler, "_configure_box_file_chunks", None)
        can_offer_chunks = callable(prepare_chunks) and callable(configure_chunks)
        supports_binary = (
            getattr(
                getattr(self.handler, "conn", None), "supports_binary_frames", False
            )
            is True
        )
        transport_keys = {
            CAP_FILE_CHUNK_256K,
            "file_chunk_max_bytes",
            CAP_FILE_CHUNK_BINARY,
        }
        payload = {
            key: value for key, value in config.items() if key not in transport_keys
        }
        payload["protocol_version"] = BOX_PROTOCOL_VERSION
        if can_offer_chunks:
            supported_max_fn = getattr(
                self.handler, "_supported_box_file_chunk_max_bytes", None
            )
            candidate_max = (
                supported_max_fn(binary=supports_binary)
                if callable(supported_max_fn)
                else None
            )
            offered_max = (
                max(
                    BOX_FILE_CHUNK_LENGTH,
                    min(candidate_max, BOX_FILE_CHUNK_MAX_LENGTH),
                )
                if type(candidate_max) is int
                else BOX_FILE_CHUNK_MAX_LENGTH
            )
            # The peer may send a large or binary chunk before our INIT waiter resumes.
            prepare_chunks(
                max_chunk_bytes=offered_max,
                binary=supports_binary,
            )
            configure_chunks(False)
            payload[CAP_FILE_CHUNK_256K] = True
            payload["file_chunk_max_bytes"] = offered_max
            if supports_binary:
                payload[CAP_FILE_CHUNK_BINARY] = True
        result = await self._call(LangBotToBoxAction.INIT, payload)
        version, capabilities = parse_init_negotiation(result)
        if can_offer_chunks:
            if CAP_FILE_CHUNK_256K in capabilities:
                raw_max = result.get("file_chunk_max_bytes")
                negotiated_max = (
                    raw_max
                    if (
                        type(raw_max) is int
                        and BOX_FILE_CHUNK_LENGTH <= raw_max <= offered_max
                    )
                    else BOX_FILE_CHUNK_LENGTH
                )
                negotiated_binary = (
                    CAP_FILE_CHUNK_BINARY in capabilities and supports_binary
                )
                configure_chunks(
                    True,
                    max_chunk_bytes=negotiated_max,
                    binary=negotiated_binary,
                )
            else:
                configure_chunks(False)
        if not NETWORK_WORKSPACE_REQUIREMENTS.issubset(capabilities):
            raise BoxRuntimeCompatibilityError(
                "Network workspaces require an updated Box Runtime"
            )
        if provider.version_actions and "workspace_operations" not in capabilities:
            raise BoxRuntimeCompatibilityError(
                "Native workspace storage requires an updated Box Runtime"
            )
        if provider.feature and provider.feature not in capabilities:
            raise BoxRuntimeCompatibilityError(
                f"{provider.label} workspaces require an updated Box Runtime"
            )
        if self._handler is handler:
            self.protocol_version = version
            self.capabilities = capabilities

    async def cleanup_run_files(
        self,
        session_id: str,
        io_scope: str,
        action_context: ActionContext | None = None,
        *,
        expected_session_generation: str | None = None,
    ) -> dict:
        if action_context is None:
            raise ValueError("Run cleanup requires a trusted Workspace context")
        return await self._call(
            LangBotToBoxAction.CLEANUP_RUN_FILES,
            {
                "session_id": session_id,
                "io_scope": io_scope,
                **(
                    {"expected_session_generation": expected_session_generation}
                    if expected_session_generation is not None
                    else {}
                ),
            },
            timeout=105.0 if CAP_MANAGED_TURN_RELEASE in self.capabilities else 45.0,
            action_context=action_context,
        )

    async def upsert_sandbox_admission_grant(
        self, grant: SandboxAdmissionGrant
    ) -> dict:
        return await self._call(
            LangBotToBoxAction.UPSERT_SANDBOX_ADMISSION_GRANT,
            grant.model_dump(mode="json"),
        )

    async def revoke_sandbox_admission_grant(
        self, revocation: SandboxAdmissionRevocation
    ) -> dict:
        return await self._call(
            LangBotToBoxAction.REVOKE_SANDBOX_ADMISSION_GRANT,
            revocation.model_dump(mode="json", exclude_defaults=True),
            timeout=30.0,
        )

    async def finalize_usage(self) -> None:
        await self._call(LangBotToBoxAction.FINALIZE_USAGE, {}, timeout=60.0)

    async def peek_usage_records(self, limit: int = 200, offset: int = 0) -> list[dict]:
        data = await self._call(
            LangBotToBoxAction.PEEK_USAGE_RECORDS,
            {"limit": limit, "offset": offset},
            timeout=30.0,
        )
        if not isinstance(data, dict) or not isinstance(data.get("records"), list):
            raise BoxError("Invalid sandbox usage queue response")
        return data["records"]

    async def ack_usage_records(self, event_ids: list[str]) -> int:
        data = await self._call(
            LangBotToBoxAction.ACK_USAGE_RECORDS,
            {"event_ids": list(event_ids)},
            timeout=30.0,
        )
        return int(data.get("acked", 0)) if isinstance(data, dict) else 0
