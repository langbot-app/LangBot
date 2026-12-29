"""Authenticated dashboard metadata, not model- or tool-generated reply content."""

from dataclasses import dataclass
from typing import Literal

from ...sources.websocket_adapter import WebSocketMessage


@dataclass
class DebugToolOutcome:
    failed: bool = False

    async def __call__(self, event: dict) -> None:
        # A later success cannot erase an earlier failure. Never inspect tool output.
        if event.get('type') == 'tool.call.completed' and (event.get('data') or {}).get('error'):
            self.failed = True

    @classmethod
    def failed_for(cls, source) -> bool:
        outcome = getattr(source, '_runner_result_observer', None)
        return isinstance(outcome, cls) and outcome.failed


class DebugFailedReply(WebSocketMessage):
    tool_failed: Literal[True] = True
