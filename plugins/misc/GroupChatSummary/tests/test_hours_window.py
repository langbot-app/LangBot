"""A time-based summary covers the whole period, not just the default count."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from langbot_plugin.api.proxies.invocation import bind_invocation
from langbot_plugin.entities.io.context import InstallationBinding

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from components.commands.summary import Summary  # noqa: E402
from components.tools.summarize_group_chat import SummarizeGroupChat  # noqa: E402
from main import GroupChatSummary  # noqa: E402

BINDING = InstallationBinding(
    instance_uuid="instance-1",
    workspace_uuid="workspace-1",
    installation_uuid="installation-1",
    runtime_revision=1,
    artifact_digest="a" * 64,
)
SESSION = SimpleNamespace(launcher_type=SimpleNamespace(value="group"), launcher_id="1")


def _summarized(ages_in_hours: list[float], run) -> list[str]:
    """Return the messages sent to the LLM when ``run(plugin)`` asks for a summary.

    The group holds one message per entry of ``ages_in_hours``, oldest first.
    """
    seen: list[str] = []

    async def invoke_llm(llm_model_uuid, messages):
        prompt = messages[0].content[0].text
        seen.extend(line.split(": ", 1)[1] for line in prompt.splitlines() if "] tester: " in line)
        return SimpleNamespace(content="summary")

    async def scenario():
        plugin = GroupChatSummary()
        plugin.plugin_runtime_handler = SimpleNamespace()
        plugin.invoke_llm = invoke_llm
        with bind_invocation(plugin.plugin_runtime_handler, config={"model": "m"}, binding=BINDING):
            state = await plugin._state()
            now = time.time()
            state.message_buffer["group_1"] = [
                {"sender_id": "7", "sender": "tester", "text": f"m-{i}", "time": now - age * 3600}
                for i, age in enumerate(ages_in_hours)
            ]
            await run(plugin)

    asyncio.run(scenario())
    return seen


def _command(*params: str):
    async def run(plugin):
        command = Summary()
        command.plugin = plugin
        context = SimpleNamespace(session=SESSION, crt_command="", crt_params=list(params))

        def shift():
            context.crt_command = context.crt_params[0] if context.crt_params else ""
            context.crt_params = context.crt_params[1:]

        context.shift = shift
        async for _ in command._execute(context):
            pass

    return run


def _tool(**params):
    async def run(plugin):
        tool = SummarizeGroupChat()
        tool.plugin = plugin
        await tool.call(params, SESSION, 1)

    return run


# 50 messages from two days ago, then 250 from the last three hours.
AGES = [48.0] * 50 + [2.0] * 250
LAST_HOURS = [f"m-{i}" for i in range(50, 300)]


@pytest.mark.parametrize(
    "run",
    [
        _command("hours", "3"),
        _tool(hours=3),
        # The tool documents that hours take priority over the count.
        _tool(hours=3, count=20),
    ],
    ids=["command", "tool", "tool-with-count"],
)
def test_hours_cover_every_message_of_the_period(run):
    assert _summarized(AGES, run) == LAST_HOURS


@pytest.mark.parametrize(
    ("run", "expected"),
    [(_command(), 100), (_tool(), 100), (_tool(count=20), 20)],
    ids=["command", "tool", "tool-with-count"],
)
def test_the_count_applies_without_hours(run, expected):
    assert _summarized(AGES, run) == [f"m-{i}" for i in range(300 - expected, 300)]
