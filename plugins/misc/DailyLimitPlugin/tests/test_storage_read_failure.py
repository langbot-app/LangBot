"""A failed storage read must not reset the limits saved on the management page."""

from __future__ import annotations

import asyncio

import pytest
from langbot_plugin.api.proxies.invocation import bind_invocation
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.entities.io.errors import (
    ActionCallError,
    ActionCallTimeoutError,
    ConnectionClosedError,
)

from test_installation_scoped_daily_limit import CONFIG_A, FakeHost, _binding, _plugin, plugin_main


class _FailingHost(FakeHost):
    """Raises ``read_error`` for storage reads while it is set."""

    read_error: Exception | None = None

    async def call_action(self, action, data):
        if self.read_error is not None and action == Action.GET_PLUGIN_STORAGE:
            raise self.read_error
        return await super().call_action(action, data)


@pytest.mark.parametrize(
    "error",
    [
        ActionCallError("Runtime connection is busy (max 128 concurrent actions)"),
        ActionCallTimeoutError("Action get_plugin_storage call timed out"),
        ConnectionClosedError("Connection closed"),
    ],
    ids=["busy", "timeout", "closed"],
)
def test_saved_limits_survive_a_failed_read_after_a_restart(error):
    async def scenario():
        host = _FailingHost()
        with bind_invocation(host, config=CONFIG_A, binding=_binding("installation-a")):
            plugin = _plugin(host)
            await plugin.check_and_count("group:1", "group:1")
            await plugin.update_settings({"default_limit": 20})
            await plugin.set_session_limit("group:1", 7)

            restarted = _plugin(host)
            host.read_error = error
            with pytest.raises(type(error)):
                await restarted.check_and_count("person:2", "person:2")

            host.read_error = None
            await restarted.check_and_count("person:2", "person:2")
            return await _plugin(host).snapshot()

    snapshot = asyncio.run(scenario())

    assert snapshot["settings"]["default_limit"] == 20
    limits = {row["id"]: (row["limit"], row["count"]) for row in snapshot["sessions"]}
    assert limits == {"group:1": (7, 1), "person:2": (None, 1)}


@pytest.mark.parametrize("prefix", ["", "ActionCallError: "])
def test_missing_state_is_still_seeded_from_the_config(prefix):
    async def scenario():
        host = _FailingHost()
        binding = _binding("installation-a")
        key = plugin_main.storage_key(plugin_main.installation_scope(binding))
        # LangBot answers a read of a key that was never written with this error.
        host.read_error = ActionCallError(f"{prefix}Storage with key {key} not found")
        with bind_invocation(host, config=CONFIG_A, binding=binding):
            return await _plugin(host).snapshot()

    assert asyncio.run(scenario())["settings"]["default_limit"] == CONFIG_A["daily_limit"]
