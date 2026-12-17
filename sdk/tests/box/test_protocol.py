"""Socket-free Box INIT contract tests."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.errors import BoxRuntimeCompatibilityError
from langbot_plugin.box.protocol import build_init_capabilities, parse_init_negotiation


_REQUIRED = {"network_workspace", "directory_archive", "artifact_cache_preflight"}


def test_build_capabilities_is_sorted_and_only_advertises_agreed_options():
    assert build_init_capabilities(
        network_workspace=True,
        directory_archive=True,
        artifact_cache_preflight=True,
        managed_turn_release=True,
        file_chunk_256k=True,
        file_chunk_binary=False,
    ) == (
        "artifact_cache_preflight",
        "directory_archive",
        "durable_workspace_checkpoints",
        "file_chunk_256k",
        "managed_e2b_pause_reconcile",
        "managed_turn_release",
        "network_workspace",
        "structured_box_error",
        "timeout_retirement_recovery",
    )


def test_legacy_flags_require_exact_true():
    assert parse_init_negotiation(
        {
            "initialized": True,
            "file_chunk_max_bytes": True,
            "network_workspace": True,
            "juicefs_workspace": True,
            "file_chunk_binary": 1,
            "file_chunk_256k": "true",
            "managed_turn_release": False,
        }
    ) == (1, frozenset({"network_workspace", "juicefs_workspace"}))


def test_mixed_ack_preserves_unknown_names_and_caps_version():
    result = {
        "protocol_version": 3,
        "capabilities": ["future", "future", "directory_archive", None, {}],
        "artifact_cache_preflight": True,
    }
    assert parse_init_negotiation(result) == (
        2,
        frozenset({"future", "directory_archive", "artifact_cache_preflight"}),
    )
    assert parse_init_negotiation(result, max_supported_version=1)[0] == 1


@pytest.mark.parametrize("version", [None, True, False, 0, -1, 1.5, "2"])
def test_invalid_version(version):
    with pytest.raises(BoxRuntimeCompatibilityError, match="protocol_version"):
        parse_init_negotiation({"protocol_version": version})


@pytest.mark.asyncio
async def test_client_negotiates_per_connection_and_clears_failed_init():
    client = ActionRPCBoxClient(logging.getLogger(__name__))
    assert (client.protocol_version, client.capabilities) == (1, frozenset())
    names = _REQUIRED | {"managed_turn_release"}
    call = AsyncMock(return_value={"protocol_version": 2, "capabilities": list(names)})
    client.set_handler(SimpleNamespace(call_action=call))
    await client.init({})
    assert call.await_args.args[1] == {"protocol_version": 2}
    assert client.protocol_version == 2
    assert client.capabilities == names
    assert isinstance(client.capabilities, frozenset)

    client.set_handler(SimpleNamespace(call_action=call))
    assert (client.protocol_version, client.capabilities) == (1, frozenset())
    call.return_value = dict.fromkeys(_REQUIRED, True)
    await client.init({})
    assert (client.protocol_version, client.capabilities) == (1, _REQUIRED)

    call.return_value = {"protocol_version": True, **call.return_value}
    with pytest.raises(BoxRuntimeCompatibilityError):
        await client.init({})
    assert (client.protocol_version, client.capabilities) == (1, frozenset())
