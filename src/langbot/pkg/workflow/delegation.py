"""Saved Workflow policy for private, manager-owned EBA assignments."""

from __future__ import annotations

import base64
import contextlib
import time

import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain

from ..agent.runner.handoff import _digest, _identity
from ..agent.runner.input_media import MAX_ATTACHMENT_BYTES, MAX_RUN_READ_BYTES, read_component_bytes
from ..entity.persistence.workflow import Workflow
from .delegation_config import DelegationConfigError, parse_dispatch, parse_receipt


def select_named(names, available):
    """Preserve policy order. Reject missing and ambiguous names including same-name corrections."""
    selected = {}
    for key, name in available:
        if name in names:
            if name in selected:
                raise ValueError('Ambiguous file selection')
            selected[name] = key
    if len(selected) != len(names):
        raise ValueError('A selected file is unavailable')
    return [selected[name] for name in names]


def dispatches(graph):
    return {n['id']: parse_dispatch(n['config']) for n in graph.get('nodes', []) if n.get('type') == 'dispatch_agent'}


async def _target(ap, owner, caller, target):
    handoffs = ap.agent_run_orchestrator.handoffs
    binding = await handoffs._binding(caller, target)
    grant = await ap.artifact_publication_service.snapshot_for_run(caller, 'agent', target)
    if grant and [grant['manager_type'], grant['manager_id']] != owner:
        raise PermissionError('The selected Agent publishes to a different manager')
    agent = await ap.agent_service.get_agent(caller, target)
    return dict(
        target=target,
        agent=_digest(agent['config']),
        binding=_digest(binding.model_dump(mode='json')),
        publication=grant,
    )


async def approve(ap, caller, graph):
    """Only a direct account/key can authorize the saved definition. Never read an owner from the graph."""
    try:
        choices = dispatches(graph)
        for node in graph['nodes']:
            if node['type'] == 'agent_receipt':
                parse_receipt(node['config'])
    except DelegationConfigError:
        # Incomplete drafts and imported templates must clear any earlier approval.
        return None
    if not choices:
        return None
    _, owner = _identity(caller, 'workflow-approval')
    manager = await ap.agent_run_orchestrator.handoffs._authorized_caller(caller)
    targets = {}
    for choice in choices.values():
        target = choice['target_uuid']
        if target not in targets:
            targets[target] = await _target(ap, owner, manager, target)
    for node in graph['nodes']:
        if node['type'] == 'agent_receipt':
            spec = parse_receipt(node['config'])
            if spec['reply_files']:
                source = choices.get(spec['dispatch_id'])
                if not source or not targets[source['target_uuid']]['publication']:
                    raise ValueError('File delivery requires Agent publication to the approving manager')
    return dict(owner=owner, targets=targets, graph=_digest(graph))


async def authorize(ap, execution, policy):
    """Intersect the original approval with the live graph, manager, target and destination."""
    async with ap.persistence_mgr.tenant_uow(execution.workspace_uuid) as uow:
        row = (
            await uow.execute(
                sa.select(Workflow.delegation_approval, Workflow.config_revision, Workflow.graph).where(
                    Workflow.workspace_uuid == execution.workspace_uuid, Workflow.uuid == policy['workflow']
                )
            )
        ).first()
    if not row or not row[0] or row[1] != policy['revision'] or _digest(row[2]) != row[0]['graph']:
        raise PermissionError('Workflow approval changed')
    approval = row[0]
    caller = await ap.artifact_service.resolve_owner(execution, *approval['owner'])
    caller = await ap.agent_run_orchestrator.handoffs._authorized_caller(caller)
    choice = dispatches(row[2])[policy['node']]
    target = choice['target_uuid']
    if (
        choice['bot_uuid'] != policy['bot']
        or policy['chat'] not in choice['allowed_chats']
        or policy['sender'] not in choice['allowed_senders']
        or target != policy['target']
        or await _target(ap, approval['owner'], caller, target) != approval['targets'][target]
    ):
        raise PermissionError('Workflow delegation is no longer authorized')
    return caller, approval['targets'][target]


async def _inputs(ap, runtime, caller, names):
    """Only top-level native file components count. Templates cannot select paths or extra resources."""
    entry = runtime.checkpoint
    delivery = runtime.delivery
    event = delivery['_platform_event']
    ids = []
    missing = [n for n in names if n not in entry.data['files']]
    parts = select_named(missing, [(p, p.name) for p in event.message_chain if isinstance(p, File)])
    selected = dict(zip(missing, parts, strict=True))
    for name in names:
        if name not in entry.data['files']:
            limit = min(MAX_ATTACHMENT_BYTES, MAX_RUN_READ_BYTES - entry.data['input_bytes'])
            if limit <= 0:
                raise ValueError('Workflow file budget exhausted')
            result = await read_component_bytes(selected[name], adapter=delivery['_delivery_adapter'], max_bytes=limit)
            if result is None:
                raise ValueError('Selected attachment is unavailable')
            content, mime = result
            created = await ap.artifact_service.create(caller, name, content, mime, ttl_seconds=3600)
            entry.data['files'][name] = created['id']
            entry.data['input_bytes'] += len(content)
        ids.append(entry.data['files'][name])
    return ids


async def dispatch(ap, runtime, node, instruction):
    from .agents import occurrence_request_id

    record = runtime.checkpoint
    state = record.data
    spec = parse_dispatch(record.dispatches[node])
    policy = dict(
        workflow=runtime.workflow_uuid,
        revision=state['revision'],
        node=node,
        target=spec['target_uuid'],
        bot=state['bot'],
        sender=state['sender'],
        chat=state['chat'],
    )
    caller, target = await authorize(ap, runtime.execution_context, policy)
    request_id = occurrence_request_id(runtime, str(state['seq']))
    prior = state['assignments'].get(node)
    handoffs = ap.agent_run_orchestrator.handoffs
    if prior and prior['request_id'] == request_id:
        try:
            receipt = await handoffs.receipt(caller, request_id)
        except FileNotFoundError:
            if prior['text_hash'] != _digest(instruction):
                raise ValueError('Workflow instruction changed before acceptance') from None
        else:
            return dict(request_id=request_id, run_id=receipt['run_id'], status=receipt['status'])
    else:
        if not instruction.strip() or len(instruction) > 20000:
            raise ValueError('Missing or oversized dispatch instruction')
        if state['attempts'] >= 32:
            raise ValueError('Workflow dispatch limit reached')
        ids = await _inputs(ap, runtime, caller, spec['input_files'])
        prior = state['assignments'][node] = dict(
            request_id=request_id,
            policy=policy,
            ids=ids,
            text_hash=_digest(instruction),
            deadline=time.time() + spec['ttl_seconds'],
        )
        state['attempts'] += 1
        await record.save('ready')
    if time.time() >= prior['deadline']:
        raise TimeoutError('Workflow assignment expired before submission')
    receipt = await handoffs.submit(
        caller,
        request_id,
        spec['target_uuid'],
        instruction,
        source='workflow',
        artifact_ids=prior['ids'],
        ttl_seconds=spec['ttl_seconds'],
        workflow_policy=policy,
        expected_target=target,
    )
    return dict(request_id=request_id, **receipt)


async def wait_for_receipt(handoffs, caller, item, runtime):
    async with contextlib.AsyncExitStack() as stack:
        for pause in (runtime.pause, runtime.idle):
            if pause:
                await stack.enter_async_context(pause())
        return await handoffs.wait_for_receipt(caller, item['request_id'], item['deadline'] + 15)


async def deliver_files(ap, runtime, item, receipt, names):
    """Persist the send intent before leaving Core. An unknown acknowledgement is never retried."""
    entry = runtime.checkpoint
    state = entry.data
    caller, _ = await authorize(ap, runtime.execution_context, item['policy'])
    files = ap.artifact_service
    outputs = [await files.get(caller, key) for key in receipt['output_artifact_ids']]
    chain = MessageChain([])
    chosen = []
    for meta in select_named(names, [(row, row['name']) for row in outputs]):
        key = meta['id']
        name = meta['name']
        if key in state['delivered']:
            raise ValueError('Output already delivered')
        remaining = MAX_RUN_READ_BYTES - state['output_bytes']
        if not 0 < meta['size'] <= min(remaining, MAX_ATTACHMENT_BYTES):
            raise ValueError('Workflow output exceeds the file budget')
        result = await files.read(caller, key, max_bytes=min(remaining, MAX_ATTACHMENT_BYTES))
        content = result['content']
        state['output_bytes'] += len(content)
        chain.append(File(name=name, size=len(content), base64=base64.b64encode(content).decode()))
        chosen.append(key)
    await authorize(ap, runtime.execution_context, item['policy'])
    state['delivery'] = dict(
        request_id=item['request_id'],
        run_id=receipt['run_id'],
        status='completed',
        output_artifact_ids=receipt['output_artifact_ids'],
    )
    await entry.save('sending')
    try:
        denied = await runtime.reply(chain)
    except Exception:
        raise RuntimeError('Workflow delivery unconfirmed; check the original conversation before retrying') from None
    if denied:
        raise PermissionError('The original conversation rejected delivery')
    state['delivered'].extend(chosen)
    await entry.save('sent')
    return 'delivered'


async def run(kind, config, message, ap, runtime, node):
    if runtime.test or runtime.simulate:
        response = dict(status='simulated', request_id='', run_id='')
        if kind == 'agent_receipt':
            response.update(output_artifact_ids=[], delivery='none')
        return response
    if not runtime.checkpoint or runtime.depth or runtime.checkpoint.data.get('cursor') != node:
        raise PermissionError('Delegation requires a saved, directly routed message workflow')
    if kind == 'dispatch_agent':
        return await dispatch(ap, runtime, node, config.get('text') or message['text'])
    spec = parse_receipt(runtime.checkpoint.receipts[node])
    item = runtime.checkpoint.data['assignments'].get(spec['dispatch_id'])
    if not item:
        raise ValueError('Workflow dispatch missing')
    caller, _ = await authorize(ap, runtime.execution_context, item['policy'])
    if runtime.checkpoint.data['phase'] == 'sent':
        return dict(**runtime.checkpoint.data['delivery'], delivery='delivered')
    bridge = ap.agent_run_orchestrator.handoffs
    if spec['action'] == 'wait':
        receipt = await wait_for_receipt(bridge, caller, item, runtime)
    else:
        if spec['action'] == 'cancel':
            await bridge.cancel(caller, item['request_id'])
        receipt = await bridge.receipt(caller, item['request_id'])
    await authorize(ap, runtime.execution_context, item['policy'])
    delivery = 'none'
    if receipt['status'] == 'completed' and spec['reply_files']:
        delivery = await deliver_files(ap, runtime, item, receipt, spec['reply_files'])
    platform_id = (runtime.checkpoint.data.get('delivery') or {}).get('message_id', '')
    return dict(request_id=item['request_id'], delivery=delivery, message_id=platform_id, **receipt)
