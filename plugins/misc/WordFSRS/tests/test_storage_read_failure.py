"""A failed storage read must not be taken for an empty deck."""

from __future__ import annotations

import asyncio

import pytest
from langbot_plugin.api.proxies.invocation import bind_invocation
from langbot_plugin.entities.io.errors import (
    ActionCallError,
    ActionCallTimeoutError,
    ConnectionClosedError,
)

from test_shared_runtime import CONFIGS, SESSION, _binding, _deck_key, _Host, _shared_plugin


class _FailingHost(_Host):
    """Raises ``read_error`` for storage reads while it is set."""

    read_error: Exception | None = None

    async def call_action(self, action, data, *args, **kwargs):
        if self.read_error is not None and action.value == "get_plugin_storage":
            raise self.read_error
        return await super().call_action(action, data, *args, **kwargs)


@pytest.mark.parametrize(
    "error",
    [
        ActionCallError("Runtime connection is busy (max 128 concurrent actions)"),
        ActionCallTimeoutError("Action get_plugin_storage call timed out"),
        ConnectionClosedError("Connection closed"),
    ],
    ids=["busy", "timeout", "closed"],
)
def test_adding_a_word_keeps_the_deck_when_it_cannot_be_read(error):
    async def scenario():
        host = _FailingHost()
        plugin = _shared_plugin(host)
        with bind_invocation(host, config=CONFIGS["a"], binding=_binding("a")):
            await plugin.add_word(SESSION, "apple")
            await plugin.add_word(SESSION, "banana")

            host.read_error = error
            with pytest.raises(type(error)):
                await plugin.add_word(SESSION, "cherry")
            assert set(host.deck("a")["cards"]) == {"apple", "banana"}

            host.read_error = None
            await plugin.add_word(SESSION, "cherry")
        return host.deck("a")

    assert set(asyncio.run(scenario())["cards"]) == {"apple", "banana", "cherry"}


@pytest.mark.parametrize("prefix", ["", "ActionCallError: "])
def test_a_missing_deck_is_still_an_empty_one(prefix):
    async def scenario():
        host = _FailingHost()
        # LangBot answers a read of a key that was never written with this error.
        host.read_error = ActionCallError(f"{prefix}Storage with key {_deck_key('a')} not found")
        plugin = _shared_plugin(host)
        with bind_invocation(host, config=CONFIGS["a"], binding=_binding("a")):
            created, _ = await plugin.add_word(SESSION, "apple")
        return created, host.deck("a")

    created, deck = asyncio.run(scenario())

    assert created
    assert set(deck["cards"]) == {"apple"}
