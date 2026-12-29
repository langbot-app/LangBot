"""Box-specific action types for the action RPC protocol."""

from __future__ import annotations

from langbot_plugin.entities.io.actions.enums import ActionType


class LangBotToBoxAction(ActionType):
    """Actions sent from LangBot to the Box runtime."""

    INIT = "box_init"  # Initialize with full box config (highest priority)
    UPSERT_SANDBOX_ADMISSION_GRANT = "box_upsert_sandbox_admission_grant"
    REVOKE_SANDBOX_ADMISSION_GRANT = "box_revoke_sandbox_admission_grant"
    HEALTH = "box_health"
    STATUS = "box_status"
    EXEC = "box_exec"
    FILE_OPERATION = "box_file_operation"
    DELETE_SESSION_GENERATION = "box_delete_session_generation"
    RENEW_MANAGED_TURN = "box_renew_managed_turn"
    UPLOAD_FILE = "box_upload_file"
    DOWNLOAD_FILE = "box_download_file"
    CLEANUP_RUN_FILES = "box_cleanup_run_files"
    PREPARE_ARTIFACT = "box_prepare_artifact"
    DELETE_FILE_TRANSFER = "box_delete_file_transfer"
    CREATE_SESSION = "box_create_session"
    GET_SESSION = "box_get_session"
    GET_SESSIONS = "box_get_sessions"
    DELETE_SESSION = "box_delete_session"
    RETAIN_MANAGED_TURN = "box_retain_managed_turn"
    FINISH_MANAGED_TURN = "box_finish_managed_turn"
    FINISH_DURABLE_TURN = "box_finish_durable_turn"
    DELETE_DURABLE_WORKSPACE = "box_delete_durable_workspace"
    WORKSPACE_OPERATION = "box_workspace_operation"
    WORKSPACE_CHECKPOINT = "box_workspace_checkpoint"
    GET_DURABLE_WORKSPACE = "box_get_durable_workspace"
    MANAGED_ASSISTANT_FILES = "box_managed_assistant_files"
    START_MANAGED_PROCESS = "box_start_managed_process"
    GET_MANAGED_PROCESS = "box_get_managed_process"
    STOP_MANAGED_PROCESS = "box_stop_managed_process"
    GET_BACKEND_INFO = "box_get_backend_info"
    GET_BACKENDS = "box_get_backends"
    GET_STORAGE_ANALYSIS = "box_get_storage_analysis"
    FINALIZE_USAGE = "box_finalize_usage"
    PEEK_USAGE_RECORDS = "box_peek_usage_records"
    ACK_USAGE_RECORDS = "box_ack_usage_records"
    SHUTDOWN = "box_shutdown"
