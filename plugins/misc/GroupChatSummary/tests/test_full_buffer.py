"""A group keeps being summarized and saved after its message buffer is full.

The buffer stops growing at ``max_messages``, so its length cannot tell how many
messages arrived since the last auto-summary or the last save.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from langbot_plugin.api.proxies.invocation import bind_invocation
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.entities.io.context import InstallationBinding

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from components.commands.summary import Summary  # noqa: E402
from main import GroupChatSummary  # noqa: E402

BINDING = InstallationBinding(
    instance_uuid="instance-1",
    workspace_uuid="workspace-1",
    installation_uuid="installation-1",
    runtime_revision=1,
    artifact_digest="a" * 64,
)


class FakeHost:
    def __init__(self) -> None:
        self.rows: dict[str, bytes] = {}

    async def call_action(self, action, data):
        if action == Action.GET_PLUGIN_STORAGE:
            return {"value_base64": base64.b64encode(self.rows[data["key"]]).decode()}
        assert action == Action.SET_PLUGIN_STORAGE
        self.rows[data["key"]] = base64.b64decode(data["value_base64"])
        return {}


class Chat:
    """One group talking to the plugin; notes after which message it was summarized."""

    def __init__(self, **config) -> None:
        self.host = FakeHost()
        self.config = {"auto_summary_enabled": True, **config}
        self.sent = 0
        self.summarized_at: list[int] = []
        self.restart()

    def restart(self) -> None:
        self.plugin = GroupChatSummary()
        self.plugin.plugin_runtime_handler = self.host
        self.plugin._spawn_auto_summary = lambda *_args: self.summarized_at.append(self.sent)

    async def say(self, count: int) -> None:
        with bind_invocation(self.host, config=self.config, binding=BINDING):
            for _ in range(count):
                self.sent += 1
                await self.plugin.record_message(
                    "group", "1", "7", "tester", f"m-{self.sent}", bot_uuid="bot"
                )

    async def command(self, name: str) -> list[str]:
        command = Summary()
        command.plugin = self.plugin
        session = SimpleNamespace(
            launcher_type=SimpleNamespace(value="group"), launcher_id="1"
        )
        context = SimpleNamespace(session=session, crt_params=[])
        handler = command.registered_subcommands[name].subcommand
        with bind_invocation(self.host, config=self.config, binding=BINDING):
            return [reply.text async for reply in handler(command, context)]

    def saved_messages(self) -> list[str]:
        row = next(v for k, v in self.host.rows.items() if k.startswith("message_buffers"))
        return [message["text"] for message in json.loads(row)["group_1"]]


@pytest.mark.parametrize(
    ("max_messages", "threshold", "expected"),
    [
        (500, 200, [200, 400, 600, 800, 1000, 1200]),  # defaults
        (50, 50, list(range(50, 1201, 50))),
        (100, 300, [300, 600, 900, 1200]),  # threshold larger than the buffer
    ],
)
def test_auto_summary_keeps_running_after_the_buffer_is_full(
    max_messages, threshold, expected
):
    async def scenario():
        chat = Chat(max_messages=max_messages, auto_summary_threshold=threshold)
        await chat.say(1200)
        assert chat.summarized_at == expected

    asyncio.run(scenario())


def test_auto_summary_interval_survives_a_restart_with_a_full_buffer():
    async def scenario():
        chat = Chat(max_messages=50, auto_summary_threshold=40)
        await chat.say(100)
        assert chat.summarized_at == [40, 80]
        chat.restart()
        await chat.say(60)
        assert chat.summarized_at == [40, 80, 120, 160]

    asyncio.run(scenario())


def test_other_group_save_keeps_watermark_aligned_on_restart():
    async def scenario():
        chat = Chat(max_messages=25, auto_summary_threshold=20)
        await chat.say(34)
        assert chat.summarized_at == [20]
        # Saving a different, not-yet-full group also saves group 1's buffer.
        with bind_invocation(chat.host, config=chat.config, binding=BINDING):
            for index in range(10):
                await chat.plugin.record_message(
                    "group", "2", "7", "tester", f"other-{index}", bot_uuid="bot"
                )
        assert chat.saved_messages()[-1] == "m-34"
        chat.restart()
        await chat.say(6)
        assert chat.summarized_at == [20, 40]

    asyncio.run(scenario())


def test_clear_restarts_the_auto_summary_interval():
    async def scenario():
        chat = Chat(max_messages=500, auto_summary_threshold=20)
        await chat.say(25)
        assert await chat.command("clear") == ["✅ Cleared 25 stored messages."]
        await chat.say(19)
        assert chat.summarized_at == [20]
        await chat.say(1)
        assert chat.summarized_at == [20, 45]

        await chat.command("clear")
        chat.restart()
        await chat.say(20)
        assert chat.summarized_at == [20, 45, 65]

    asyncio.run(scenario())


def test_full_buffer_is_saved_when_its_size_is_not_a_multiple_of_ten():
    async def scenario():
        chat = Chat(max_messages=25, auto_summary_enabled=False)
        await chat.say(60)
        assert chat.saved_messages() == [f"m-{i}" for i in range(36, 61)]

    asyncio.run(scenario())
