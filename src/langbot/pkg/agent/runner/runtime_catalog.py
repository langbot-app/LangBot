"""Server-owned declarative harness catalog. Never evaluate Runner config as a command."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import sqlalchemy as sa

from ...api.context import ExecutionContext
from ...entity.persistence.execution_runtime import ExecutionRuntime
from .runtime_access import can_select
from .runtime_options import supports_options

from ...entity.runtime_harness import HarnessSpec, builtin_harnesses, harness_label
from .descriptor import RunnerDescriptor


def harness_catalog() -> dict[str, HarnessSpec]:
    specs = builtin_harnesses()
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


def runtime_descriptor(
    node: str,
    spec: HarnessSpec,
    *,
    display_name: str | None = None,
    requires_saved_binding: bool = False,
    runtime_options: bool = False,
) -> RunnerDescriptor:
    name = harness_label(spec.id)
    label = f'{name} · {display_name or node} (lbctl)'
    descriptor = RunnerDescriptor(
        id=f'runtime:{node}/{spec.id}',
        source='runtime',
        requires_saved_binding=requires_saved_binding,
        plugin_author='runtime',
        plugin_name=node,
        runner_name=spec.id,
        label={'en_US': label, 'zh_Hans': label},
        description={'en_US': 'Run on a connected lbctl machine', 'zh_Hans': '在已连接的 lbctl 执行机上运行'},
        usages=['agent'],
        config_schema=[
            _field('session-prompt', 'prompt-editor', 'Session prompt', '会话提示词', []),
            _field('knowledge-bases', 'knowledge-base-multi-selector', 'Knowledge bases', '知识库', []),
            _field('knowledge-tool-enabled', 'boolean', 'Expose knowledge lookup tool', '启用知识检索工具', False),
            _field('on-demand-inputs', 'boolean', 'Download inputs on demand', '按需下载输入附件', False),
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
    if runtime_options and supports_options(spec):
        descriptor.config_schema.append(
            {
                **_field('runtime-options', 'runtime-options', 'Runtime model', '运行时模型', {}),
                'runtime_id': node,
                'harness_id': spec.id,
            }
        )
    return descriptor


async def connected_runners(ap, execution, context, *, for_dispatch=False):
    """Never cache a personal device in the workspace-wide plugin catalog."""
    from .runtime_gateway import gateway_for

    peers = gateway_for(ap).connections(execution)
    if not peers:
        return []
    names = {node: node for node, peer in peers.items() if not peer.paired}
    personal = set()
    paired = [node for node, peer in peers.items() if peer.paired]
    if paired:
        async with ap.persistence_mgr.tenant_uow(execution.workspace_uuid) as uow:
            result = await uow.execute(
                sa.select(ExecutionRuntime).where(
                    ExecutionRuntime.workspace_uuid == execution.workspace_uuid, ExecutionRuntime.runtime_id.in_(paired)
                )
            )
            for machine in result.scalars():
                # Background EBA dispatch has no editing account. The gateway
                # verifies the persisted processor binding before sending any data.
                if can_select(context, machine) or (for_dispatch and isinstance(context, ExecutionContext)):
                    names[machine.runtime_id] = machine.name
                    if not machine.shared:
                        personal.add(machine.runtime_id)
    catalog = harness_catalog()
    return [
        runtime_descriptor(
            node,
            catalog[name],
            display_name=names[node],
            requires_saved_binding=node in personal,
            runtime_options=peers[node].runtime_options,
        )
        for node in sorted(names)
        for name in sorted(peers[node].harnesses)
        if name in catalog and not peers[node].closed
    ]
