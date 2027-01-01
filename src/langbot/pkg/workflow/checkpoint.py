"""Workflow execution leases and a bounded cursor at durable Agent handoffs."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import time
import uuid

import sqlalchemy as sa

from ..entity.persistence.workflow import WorkflowExecution as Run
from ..entity.persistence.workflow import WorkflowExecutionStep as Step
from ..persistence.dialect import upsert_insert
from ..storage.media import MediaCache
from .receipts import hide

LEASE_SECONDS = 15
MAX_CHECKPOINT_BYTES = 1024 * 1024
UNCONFIRMED = 'Workflow delivery unconfirmed; check the original conversation before retrying'
SAFE = frozenset({'dispatch_agent', 'agent_receipt', 'condition', 'transform', 'set', 'loop', 'random', 'start'})


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _deadline():
    return now() + timedelta(seconds=LEASE_SECONDS)


def identity(runtime, workflow):
    event = runtime.delivery['_platform_event']
    if not event.message_id or not event.timestamp:
        raise ValueError('An identified platform event is required for delegation')
    key = [
        runtime.execution_context.workspace_uuid,
        workflow,
        runtime.execution_context.bot_uuid,
        event.adapter_name,
        event.chat_type.value,
        str(event.chat_id),
        str(event.sender.id),
        str(event.message_id),
        event.timestamp,
        event.thread_id,
    ]
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(key)))


def _private_copy(value, secrets):
    if hide(value, secrets) != value or MediaCache.redact_inline_images(value) != value:
        raise ValueError('Workflow continuation cannot contain secret values or inline media')
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    if len(encoded.encode()) > MAX_CHECKPOINT_BYTES:
        raise ValueError('Workflow continuation exceeds the 1 MiB limit')
    return json.loads(encoded)


def step_record(step, workspace, execution, secrets):
    def as_text(value):
        return json.dumps(hide(MediaCache.redact_inline_images(value), secrets), ensure_ascii=False)

    return {
        **step,
        'inputs': as_text(step['inputs']),
        'outputs': as_text(step['outputs']),
        'error': hide(step['error'], secrets),
        'execution_uuid': execution,
        'workspace_uuid': workspace,
    }


class Checkpoint:
    def __init__(self, ap, runtime, workflow, secrets):
        self.db = ap.persistence_mgr
        self.workspace = runtime.execution_context.workspace_uuid
        self.execution = runtime.run_id
        self.secrets = secrets
        self.dispatches = {n['id']: n['config'] for n in workflow['graph']['nodes'] if n['type'] == 'dispatch_agent'}
        self.receipts = {n['id']: n['config'] for n in workflow['graph']['nodes'] if n['type'] == 'agent_receipt'}
        self.persisted = 0
        self.prior = []
        self.token = uuid.uuid4().hex
        self.resuming = runtime.resume is not None
        if self.resuming:
            self.token, self.data = runtime.resume
            if self.data['revision'] != workflow['config_revision']:
                raise PermissionError('Saved workflow changed while waiting')
            return
        event = runtime.delivery['_platform_event']
        source = getattr(event, 'source_platform_object', None)
        header = getattr(source, 'header', None)
        # No platform payload, file content, owner credentials, graph or settings in the cursor.
        projection = event.model_dump(
            mode='json',
            include={
                'message_id',
                'sender',
                'chat_type',
                'chat_id',
                'timestamp',
                'thread_id',
                'bot_role',
                'group',
                'adapter_name',
                'sender_member',
            },
        )
        self.data = dict(
            version=1,
            execution=runtime.run_id,
            revision=workflow['config_revision'],
            bot=runtime.execution_context.bot_uuid,
            bot_revision=getattr(runtime.source_bot.bot_entity, 'config_revision', None),
            sender=str(event.sender.id),
            chat=runtime.session_id.replace('_', ':', 1),
            event=projection,
            tenant=getattr(header, 'tenant_key', None),
            route=str(getattr(event, '_selected_route', {}).get('id') or ''),
            generation=runtime.execution_context.placement_generation,
            instance=runtime.execution_context.instance_uuid,
            assignments={},
            delivered=[],
            files={},
            input_bytes=0,
            output_bytes=0,
            attempts=0,
            phase='initial',
            seq=0,
        )

    def owned(self):
        return sa.and_(
            Run.workspace_uuid == self.workspace,
            Run.uuid == self.execution,
            Run.status == 'running',
            Run.lease_token == self.token,
            Run.lease_until > now(),
        )

    async def start(self, values):
        if self.resuming:
            async with self.db.tenant_uow(self.workspace) as uow:
                rows = (
                    (
                        await uow.execute(
                            sa.select(Step.__table__)
                            .where(Step.workspace_uuid == self.workspace, Step.execution_uuid == self.execution)
                            .order_by(Step.seq)
                        )
                    )
                    .mappings()
                    .all()
                )
            for row in rows:
                step = {k: v for k, v in row.items() if k not in ('id', 'execution_uuid', 'workspace_uuid')}
                self.prior.append(
                    {**step, 'inputs': json.loads(step['inputs']), 'outputs': json.loads(step['outputs'])}
                )
            self.persisted = len(self.prior)
            return True
        async with self.db.tenant_write_uow(self.workspace, operation='workflow.version') as uow:
            stmt = (
                upsert_insert(self.db, Run)
                .values(**values, lease_token=self.token, lease_until=_deadline())
                .on_conflict_do_nothing(index_elements=['uuid'])
                .returning(Run.uuid)
            )
            return (await uow.execute(stmt)).first() is not None

    async def _write(self, steps=(), **fields):
        async with self.db.tenant_write_uow(self.workspace, operation='workflow.version') as uow:
            result = await uow.execute(sa.update(Run).where(self.owned()).values(lease_until=_deadline(), **fields))
            if result.rowcount != 1:
                raise PermissionError('Workflow execution lease lost')

            for step in steps:
                await uow.execute(
                    sa.insert(Step).values(**step_record(step, self.workspace, self.execution, self.secrets))
                )
        self.persisted += len(steps)

    async def save(self, phase, steps=()):
        self.data['phase'] = phase
        await self._write(steps, continuation=_private_copy(self.data, self.secrets))

    async def heartbeat(self):
        async with self.db.tenant_scope(self.workspace):
            while True:
                await asyncio.sleep(LEASE_SECONDS / 3)
                await self._write()

    def restore(self, results, memory, steps, loops):
        state = self.data
        memory['run'] = state['memory']
        results.update(state['results'])
        steps.extend(self.prior)
        for frame in state['loops']:
            loops.append({**frame, 'step_ids': set(frame['step_ids'])})
        return state['cursor']

    async def before(self, current, kind, steps, loops, results, memory):
        # Only the initial dispatch and subsequent steps need a resumable cursor.
        if not self.data['seq'] and kind != 'dispatch_agent':
            return
        if self.resuming:
            self.resuming = False
            if self.data['cursor'] != current or self.data['seq'] != len(steps) + 1:
                raise ValueError('Invalid workflow cursor')
            return
        self.data.pop('delivery', None)
        self.data.update(
            seq=len(steps) + 1,
            cursor=current,
            loops=[{**frame, 'step_ids': sorted(frame['step_ids'])} for frame in loops],
            results={k: v for k, v in results.items() if k not in ('trigger', 'settings')},
            memory=memory['run'],
        )
        # Never repeat an interrupted operation with unknown effects. A dispatch
        # becomes resumable only after its request key and input IDs are durable.
        await self.save('ready' if kind in SAFE and kind != 'dispatch_agent' else 'uncertain', steps[self.persisted :])

    async def finish(self, final, records):
        async with self.db.tenant_write_uow(self.workspace, operation='workflow.version') as uow:
            result = await uow.execute(
                sa.update(Run)
                .where(self.owned())
                .values(**final, lease_token=None, lease_until=None, continuation=None)
            )
            if result.rowcount != 1:
                raise PermissionError('Workflow execution lease lost')
            for row in records[self.persisted :]:
                await uow.execute(sa.insert(Step).values(**row))


async def claim(ap, workspace, bots):
    """Claim only an abandoned row. The token also fences late completion from the old worker."""
    db = ap.persistence_mgr
    due = sa.and_(
        Run.workspace_uuid == workspace, Run.status == 'running', Run.lease_until <= now(), Run.bot_uuid.in_(bots)
    )
    async with db.tenant_uow(workspace) as uow:
        key = (
            await uow.execute(sa.select(Run.uuid).where(due).order_by(Run.lease_until).limit(1))
        ).scalar_one_or_none()
    if not key:
        return None
    token = uuid.uuid4().hex
    async with db.tenant_write_uow(workspace, operation='workflow.version') as uow:
        row = (
            (
                await uow.execute(
                    sa.update(Run)
                    .where(due, Run.uuid == key)
                    .values(lease_token=token, lease_until=_deadline())
                    .returning(
                        Run.uuid,
                        Run.workflow_uuid,
                        Run.bot_uuid,
                        Run.input_text,
                        Run.continuation,
                        Run.lease_token,
                    )
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None


async def recover_one(bot, row):
    state = row['continuation'] or {}
    reason = 'Workflow stopped during an operation with an unknown outcome'
    if state.get('phase') == 'sending':
        reason = UNCONFIRMED
    elif state.get('phase') in ('ready', 'sent') and state.get('version') == 1:
        try:
            await bot.resume_workflow(row)
            return
        except Exception as exc:
            reason = f'Workflow resume rejected ({type(exc).__name__})'
    workspace = bot.workspace_uuid
    async with bot.ap.persistence_mgr.tenant_write_uow(workspace, operation='workflow.version') as uow:
        result = await uow.execute(
            sa.update(Run)
            .where(
                Run.workspace_uuid == workspace,
                Run.uuid == row['uuid'],
                Run.status == 'running',
                Run.lease_token == row['lease_token'],
            )
            .values(
                status='failed', finished_at=now(), error=reason, lease_token=None, lease_until=None, continuation=None
            )
        )
        if result.rowcount == 1 and state.get('phase') == 'sending' and state.get('delivery'):
            receipt = {**state['delivery'], 'delivery': 'unconfirmed'}
            await uow.execute(
                sa.insert(Step).values(
                    workspace_uuid=workspace,
                    execution_uuid=row['uuid'],
                    seq=state['seq'],
                    node_id=state['cursor'],
                    node_type='agent_receipt',
                    node_name=state['cursor'],
                    inputs='{}',
                    outputs=json.dumps(receipt),
                    status='failed',
                    error=reason,
                    started_at=now(),
                    finished_at=now(),
                )
            )


async def recover(ap):
    """Only the live bot process can resume a conversation. No general task queue is needed."""
    active = set()
    # Idle Workspaces are probed on startup and at most once per minute.
    probes = {}

    async def invoke(bot, row):
        try:
            await bot._run_event_delivery(recover_one, bot, row)
        except Exception as exc:
            ap.logger.warning(f'Workflow recovery failed ({type(exc).__name__})')

    try:
        while True:
            await asyncio.sleep(3)
            groups = {}
            for bot in tuple(ap.platform_mgr.bots):
                if bot.enable:
                    groups.setdefault(bot.workspace_uuid, {})[bot.bot_entity.uuid] = bot
            for workspace, bots in groups.items():
                if len(active) >= 4:
                    break
                if probes.get(workspace, 0) > time.monotonic():
                    continue
                try:
                    async with ap.persistence_mgr.tenant_scope(workspace):
                        row = await claim(ap, workspace, list(bots))
                        if not row:
                            async with ap.persistence_mgr.tenant_uow(workspace) as uow:
                                deadline = (
                                    await uow.execute(
                                        sa.select(sa.func.min(Run.lease_until)).where(
                                            Run.workspace_uuid == workspace,
                                            Run.status == 'running',
                                            Run.bot_uuid.in_(bots),
                                        )
                                    )
                                ).scalar_one()
                            delay = 60 if deadline is None else max(0, (deadline - now()).total_seconds())
                            probes[workspace] = time.monotonic() + min(60, delay)
                    if row:
                        task = asyncio.create_task(invoke(bots[row['bot_uuid']], row), name='workflow-resume')
                        active.add(task)
                        task.add_done_callback(active.discard)
                except Exception as exc:
                    ap.logger.warning(f'Workflow recovery scan failed ({type(exc).__name__})')
    finally:
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
