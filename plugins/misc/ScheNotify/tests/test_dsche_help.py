"""The usage shown by ``!dsche i`` is a command that works."""

from __future__ import annotations

import asyncio
import re

import pytest
from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes
from langbot_plugin.api.proxies.invocation import bind_invocation

from test_installation_schedule import FUTURE, _context, _render, binding, build_plugin
from components.commands.dsche import DscheCommand


@pytest.mark.parametrize("language", ["en_US", "zh_Hans"])
def test_the_example_in_the_usage_deletes_a_reminder(language):
    async def scenario():
        plugin, host = build_plugin()
        first = binding("installation-a")
        dsche = DscheCommand()
        dsche.plugin = plugin

        def dsche_context(*params):
            return _context("bot", LauncherTypes.PERSON, "42", "dsche", params)

        with bind_invocation(host, config={"language": language}, binding=first):
            await plugin.add_scheduled_event(
                time=FUTURE, message="A reminder", bot_uuid="bot", target_type="person", target_id="42"
            )

            (usage,) = await _render(dsche, dsche_context("i"))
            example = re.search(r"!dsche ([\w ]*\d)", usage).group(1)
            (reply,) = await _render(dsche, dsche_context(*example.split(" ")))

            assert reply and "A reminder" in reply
            assert await plugin.get_scheduled_events() == []

        await plugin.on_installation_revoked(first)

    asyncio.run(scenario())
