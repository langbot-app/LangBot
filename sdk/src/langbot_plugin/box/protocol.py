"""Box INIT negotiation shared by the RPC client and server."""

from langbot_plugin.entities.box import (
    MAX_BATCH_BYTES as MAX_BATCH_BYTES,
    MAX_BATCH_FILE_BYTES as MAX_BATCH_FILE_BYTES,
    MAX_BATCH_FILES as MAX_BATCH_FILES,
)

from .errors import BoxRuntimeCompatibilityError

BOX_PROTOCOL_VERSION = 2
MIN_BOX_PROTOCOL_VERSION = 1

CAP_NETWORK_WORKSPACE = "network_workspace"
CAP_DIRECTORY_ARCHIVE = "directory_archive"
CAP_ARTIFACT_CACHE_PREFLIGHT = "artifact_cache_preflight"
CAP_MANAGED_TURN_RELEASE = "managed_turn_release"
CAP_MANAGED_TURN_LEASE = "managed_turn_lease"
CAP_CONDITIONAL_DELETE = "conditional_session_delete"
CAP_MANAGED_PROCESS_GENERATION = "managed_process_generation"
CAP_MANAGED_PROCESS_RECEIPT = "managed_process_receipt"
CAP_FILE_OPERATION = "typed_file_operations"
CAP_FILE_BATCH = "typed_file_batches"
CAP_RUN_OUTBOX = "run_outbox"
CAP_FILE_CHUNK_256K = "file_chunk_256k"
CAP_FILE_CHUNK_BINARY = "file_chunk_binary"
CAP_STRUCTURED_BOX_ERROR = "structured_box_error"
CAP_TIMEOUT_RETIREMENT_RECOVERY = "timeout_retirement_recovery"
CAP_MANAGED_E2B_PAUSE_RECONCILE = "managed_e2b_pause_reconcile"
CAP_DURABLE_WORKSPACE_CHECKPOINTS = "durable_workspace_checkpoints"

NETWORK_WORKSPACE_REQUIREMENTS = frozenset(
    {CAP_NETWORK_WORKSPACE, CAP_DIRECTORY_ARCHIVE, CAP_ARTIFACT_CACHE_PREFLIGHT}
)

_RUNTIME_CAPABILITIES = frozenset(
    {
        CAP_STRUCTURED_BOX_ERROR,
        CAP_TIMEOUT_RETIREMENT_RECOVERY,
        CAP_MANAGED_E2B_PAUSE_RECONCILE,
        CAP_DURABLE_WORKSPACE_CHECKPOINTS,
    }
)

_LEGACY_FLAGS = (
    NETWORK_WORKSPACE_REQUIREMENTS
    | _RUNTIME_CAPABILITIES
    | {
        CAP_MANAGED_TURN_RELEASE,
        CAP_FILE_CHUNK_256K,
        CAP_FILE_CHUNK_BINARY,
        "juicefs_workspace",
        "opensandbox_workspace",
    }
)


def build_init_capabilities(**features: bool) -> tuple[str, ...]:
    """Combine Runtime support with the feature flags acknowledged on this link."""
    enabled = {name for name, value in features.items() if value is True}
    return tuple(sorted(_RUNTIME_CAPABILITIES | enabled))


def negotiate_protocol_version(
    version: object, *, max_supported_version: int = BOX_PROTOCOL_VERSION
) -> int:
    if type(version) is not int or version < MIN_BOX_PROTOCOL_VERSION:
        raise BoxRuntimeCompatibilityError(
            "protocol_version must be a positive integer"
        )
    return min(version, max_supported_version)


def parse_init_negotiation(
    result: dict, *, max_supported_version: int = BOX_PROTOCOL_VERSION
) -> tuple[int, frozenset[str]]:
    """Read v2 names and v1 acknowledgements, including storage-provider flags."""
    if not isinstance(result, dict):
        raise BoxRuntimeCompatibilityError("Invalid Box Runtime INIT response")
    version = negotiate_protocol_version(
        result.get("protocol_version", MIN_BOX_PROTOCOL_VERSION),
        max_supported_version=max_supported_version,
    )
    names = result.get("capabilities")
    capabilities = {key for key in _LEGACY_FLAGS if result.get(key) is True}
    if isinstance(names, list):
        capabilities.update(name for name in names if isinstance(name, str) and name)
    return version, frozenset(capabilities)
