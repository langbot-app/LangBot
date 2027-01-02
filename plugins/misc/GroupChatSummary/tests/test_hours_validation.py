from types import SimpleNamespace

import pytest

from components.commands.summary import Summary
from components.tools.summarize_group_chat import SummarizeGroupChat


@pytest.mark.parametrize("hours", ["nan", "inf", "1e999"])
async def test_non_finite_hours_are_rejected_before_reading_messages(hours):
    session = SimpleNamespace(launcher_type=SimpleNamespace(value="group"), launcher_id="group-1")
    context = SimpleNamespace(session=session, crt_params=[hours])
    command = Summary()
    handler = command.registered_subcommands["hours"].subcommand
    replies = [reply.text async for reply in handler(command, context)]
    assert replies == ["Hours must be positive."]

    tool = SummarizeGroupChat()
    assert await tool.call({"hours": hours}, session, 1) == "Hours must be positive."
