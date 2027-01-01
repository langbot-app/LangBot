"""Reviewed launch templates shared by Core and the offline release signer."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

RUNTIME_NAME = r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}'
IDENTIFIER = f'^{RUNTIME_NAME}$'
RUNTIME_RUNNER_ID = re.compile(rf'runtime:({RUNTIME_NAME})/({RUNTIME_NAME})')


class Signature(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    key_id: str = Field(pattern=IDENTIFIER)
    value: str = Field(min_length=1, max_length=256)


class HarnessSpec(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    id: str = Field(pattern=IDENTIFIER)
    protocol: Literal['acp-v1', 'line-v1']
    command: str = Field(pattern=IDENTIFIER)
    args: list[str] = Field(max_length=32)
    signature: Signature | None = None


# Unsigned defaults require explicit fingerprint trust on the execution machine.
_BUILTINS = {
    'codex': ('Codex', 'codex-acp', ()),
    'claude-code': ('Claude Code', 'claude-agent-acp', ()),
    'opencode': ('OpenCode', 'opencode', ('acp',)),
    'gemini': ('Gemini CLI', 'gemini', ('--acp',)),
    'kimi': ('Kimi CLI', 'kimi', ('acp',)),
    'antigravity': ('Antigravity', 'agy', ('acp',)),
}


def builtin_harnesses() -> dict[str, HarnessSpec]:
    return {
        name: HarnessSpec(id=name, protocol='acp-v1', command=cmd, args=list(args))
        for name, (_, cmd, args) in _BUILTINS.items()
    }


def harness_label(name: str) -> str:
    return _BUILTINS[name][0] if name in _BUILTINS else name
