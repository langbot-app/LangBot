"""Server-owned declarative harness catalog. Never evaluate Runner config as a command."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .descriptor import RunnerDescriptor
from .id import RUNTIME_NAME

IDENTIFIER = f'^{RUNTIME_NAME}$'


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
    'codex': ('Codex', 'codex-acp', []),
    'claude-code': ('Claude Code', 'claude-agent-acp', []),
    'opencode': ('OpenCode', 'opencode', ['acp']),
    'gemini': ('Gemini CLI', 'gemini', ['--acp']),
    'kimi': ('Kimi CLI', 'kimi', ['acp']),
}


def harness_catalog() -> dict[str, HarnessSpec]:
    specs = {
        name: HarnessSpec(id=name, protocol='acp-v1', command=cmd, args=args)
        for name, (_, cmd, args) in _BUILTINS.items()
    }
    # A deployment can install signed replacements or additional ACP wrappers.
    # No path, executable, argv or environment comes from the conversation.
    directory = os.environ.get('LANGBOT_HARNESS_DIR')
    if directory:
        for path in sorted(Path(directory).glob('*.json')):
            # A broken override must neither re-enable an unsigned default nor
            # prevent unrelated Runners from appearing in the selector.
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
                    raise ValueError('Invalid harness file')
                spec = HarnessSpec.model_validate(json.loads(path.read_bytes()))
                if path.stem != spec.id:
                    raise ValueError('Harness ID must match its filename')
            except (OSError, ValueError, RecursionError):
                specs.pop(path.stem, None)
                logging.getLogger(__name__).warning('Skipping invalid runtime harness %r', path.name)
                continue
            specs[spec.id] = spec
    return specs


def _field(name, kind, label, chinese, default):
    return {'name': name, 'type': kind, 'label': {'en_US': label, 'zh_Hans': chinese}, 'default': default}


def runtime_descriptor(node: str, spec: HarnessSpec) -> RunnerDescriptor:
    name = _BUILTINS[spec.id][0] if spec.id in _BUILTINS else spec.id
    label = f'{name} · {node} (lbctl)'
    return RunnerDescriptor(
        id=f'runtime:{node}/{spec.id}',
        source='runtime',
        plugin_author='runtime',
        plugin_name=node,
        runner_name=spec.id,
        label={'en_US': label, 'zh_Hans': label},
        description={'en_US': 'Run on a connected lbctl machine', 'zh_Hans': '在已连接的 lbctl 执行机上运行'},
        usages=['agent'],
        config_schema=[
            _field('session-prompt', 'prompt-editor', 'Session prompt', '会话提示词', []),
            _field('knowledge-bases', 'knowledge-base-multi-selector', 'Knowledge bases', '知识库', []),
            _field('timeout', 'integer', 'Timeout in seconds', '超时秒数', 600),
            _field('reuse-session', 'boolean', 'Reuse conversation', '复用会话', True),
            _field('mcp-servers-json', 'string', 'Remote MCP servers (JSON)', '远程 MCP 服务（JSON）', '[]'),
        ],
        capabilities=dict(
            streaming=True,
            tool_calling=True,
            knowledge_retrieval=True,
            interactions=spec.protocol == 'acp-v1',
            interrupt=True,
            steering=spec.protocol == 'acp-v1',
        ),
        permissions=dict(
            tools=['detail', 'call'], knowledge_bases=['list', 'retrieve'], history=['page'], interactions=['request']
        ),
        raw_manifest={'harness_spec': spec.model_dump(exclude_none=True)},
    )


def connected_runners(ap, execution):
    from .runtime_gateway import gateway_for

    pairs = gateway_for(ap).available(execution)
    if not pairs:
        return []
    catalog = harness_catalog()
    return [runtime_descriptor(node, catalog[name]) for node, name in sorted(pairs) if name in catalog]
