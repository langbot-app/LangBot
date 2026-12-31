"""Follow actual file selections from Workflow and schedules through Agent dispatch and collection."""

from contextlib import asynccontextmanager
from dataclasses import replace
import datetime as dt
import logging
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.agent.runner import persistent_state_store
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.api.context import ExecutionContext, PrincipalContext, PrincipalType
from langbot.pkg.api.http.service.agent import AgentService
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.content import ContentAlias, ContentObject
from langbot.pkg.entity.persistence.event_log import EventLog
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.monitoring import MonitoringMessage
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.skill import SkillVersion
from langbot.pkg.entity.persistence.transcript import Transcript
from langbot.pkg.storage import artifacts
from langbot.pkg.utils import execution_lease
from langbot.pkg.workflow.agents import submit_agent
from langbot.pkg.workflow.runtime import WorkflowRuntime
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_task_publication import OWNER, _replica
from tests.unit_tests.agent import test_orchestrator_integration as fixtures

pytestmark = pytest.mark.daily_semantic
EXECUTION = ExecutionContext.from_request(OWNER)
SYSTEM = replace(EXECUTION, trigger_principal=PrincipalContext(PrincipalType.SYSTEM))


class _Reader(fixtures.FakePluginConnector):
    """Observe only what actually reaches the Runner while its grant is live."""

    def __init__(self, files):
        super().__init__()
        self.files = files
        self.reads = []

    async def run_runner(self, *, context, **kwargs):
        run = EXECUTION.for_run(context['run_id'])
        refs = [item['ref'] for item in context['input']['attachments']]
        bound = await self.files.read_bound_run_inputs(run, refs)
        self.reads.append((context['run_id'], [(key, bound[key]['content']) for key in refs]))
        yield {'type': 'run.completed', 'data': {'finish_reason': 'stop'}}


@asynccontextmanager
async def _core(root, *, initialize=False):
    async with _replica(root, [], initialize=initialize) as schedules:
        engine = schedules.repository.engine
        if initialize:
            extra = (
                Agent,
                AgentRunEvent,
                EventLog,
                Transcript,
                MonitoringMessage,
                ContentAlias,
                PluginSetting,
                SkillVersion,
                WorkspaceMetadata,
            )
            config = {'runner': {'id': fixtures.RUNNER_ID}, 'runner_config': {fixtures.RUNNER_ID: {}}}
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all, tables=[model.__table__ for model in extra])
                await conn.execute(
                    sa.insert(Agent).values(
                        uuid='report', name='Report', workspace_uuid=OWNER.workspace_uuid, config=config
                    )
                )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(execution_lease, '_scope_written_at', {})
            patch.setattr(execution_lease, '_scope_used_at', {})
            patch.setattr(persistent_state_store, '_persistent_state_store', None)
            files = schedules.ap.artifact_service
            host = fixtures.FakeApplication(_Reader(files), engine)
            host.logger = logging.getLogger(__name__)
            host.persistence_mgr = schedules.ap.persistence_mgr
            host.artifact_service = files
            host.agent_service = AgentService(host)
            registry = SimpleNamespace(get=AsyncMock(return_value=fixtures.make_descriptor()))
            host.agent_run_orchestrator = AgentRunOrchestrator(host, registry)
            yield host, schedules, host.agent_run_orchestrator.handoffs


async def _pins(engine):
    async with engine.connect() as conn:
        ref = ArtifactReference
        return set(await conn.execute(sa.select(ref.artifact_id, ref.holder_type, ref.holder_id)))


async def _step(host, ids, occurrence):
    runtime = WorkflowRuntime(EXECUTION, workflow_uuid='monthly', run_id='report-1')
    return await submit_agent(
        host, runtime, OWNER, occurrence_id=occurrence, processor_id='report', text='Summarize', artifact_ids=ids
    )


@pytest.mark.contract('semantic_artifact_workflow_delivery')
@semantic_examples
@given(
    bodies=st.lists(st.binary(max_size=48), min_size=2, max_size=4),
    invalid=st.sampled_from(['duplicate', 'missing', 'deleted']),
    position=st.integers(0, 4),
)
@example(bodies=[b'one', b'two', b'one'], invalid='missing', position=3)
@example(bodies=[b'', b'last'], invalid='duplicate', position=1)
async def test_failed_selection_can_retry_the_same_step_and_deliver_in_order_after_restart(bodies, invalid, position):
    with TemporaryDirectory() as root:
        async with _core(root, initialize=True) as (host, _, queue):
            files = host.artifact_service
            # Names and even content can repeat. Each upload has an independent lifetime.
            ids = [(await files.create(OWNER, 'sales.csv', body))['id'] for body in bodies]
            bad = ids[0] if invalid == 'duplicate' else 'art_' + '0' * 32
            if invalid == 'deleted':
                bad = (await files.create(OWNER, 'sales.csv', b'deleted'))['id']
                await files.delete(OWNER, bad)
            rejected = ids.copy()
            rejected.insert(position, bad)
            with pytest.raises(ValueError if invalid == 'duplicate' else FileNotFoundError):
                await _step(host, rejected, 'row:1')
            assert not await _pins(queue.store.engine)
            async with queue.store.engine.connect() as conn:
                assert not await conn.scalar(sa.select(AgentRun.run_id))
            first = await _step(host, ids, 'row:1')
            second = await _step(host, ids[::-1], 'row:2')
            assert first['run_id'] != second['run_id']
            assert await _pins(queue.store.engine) == {
                (key, 'queued_input', row['run_id']) for row in (first, second) for key in ids
            }
        async with _core(root) as (host, _, queue):
            assert await _step(host, ids, 'row:1') == first
            assert (await queue.cancel(OWNER, second['request_id']))['status'] == 'cancelled'
            assert await queue.process_next(EXECUTION)
            assert not await queue.process_next(EXECUTION)
            result = await queue.store.get_run(first['run_id'])
            assert result['status'] == 'completed', result['status_reason']
            assert host.plugin_connector.reads == [(first['run_id'], list(zip(ids, bodies, strict=True)))]
            assert await _step(host, ids, 'row:1') == dict(first, status='completed')
            assert not await _pins(queue.store.engine)
            for key in ids:
                assert (await host.artifact_service.delete(OWNER, key))['deleted']


def _selection(ids):
    return dict(type='agent', agent_uuid='report', prompt_template='Read', artifact_ids=ids)


@pytest.mark.contract('semantic_artifact_shared_retention')
@semantic_examples
@given(
    order=st.permutations(['release', 'cancel', 'edit']),
    replacement=st.lists(st.integers(0, 2), unique=True, max_size=3),
    retained=st.integers(0, 2),
    retire=st.sampled_from(['archive', 'delete']),
)
@example(order=['cancel', 'release', 'edit'], replacement=[2], retained=1, retire='archive')
@example(order=['edit', 'cancel', 'release'], replacement=[], retained=2, retire='delete')
async def test_queue_schedule_and_user_release_only_their_own_files(order, replacement, retained, retire):
    with TemporaryDirectory() as root:
        async with _core(root, initialize=True) as (host, schedules, queue):
            files = host.artifact_service
            ids = [(await files.create(OWNER, f'{i}.txt', b'same'))['id'] for i in range(3)]
            selected = ids[:2]
            task = await schedules.create_schedule(
                OWNER,
                dict(
                    name='Summary',
                    schedule_type='interval',
                    interval_seconds=86400,
                    timezone='UTC',
                    action_spec=_selection(selected),
                ),
            )
            task_id = task['uuid']
            queued = await _step(host, ids[1:], 'queued')
            await files.retain(OWNER, ids[retained])
            holds = {
                'principal': (f'account:{OWNER.account_uuid}', [ids[retained]]),
                'queued_input': (queued['run_id'], ids[1:]),
                'task_input': (task_id, selected),
            }
            for action in ['pause', *order, retire]:
                if action == 'pause':
                    await schedules.pause_schedule(OWNER, task_id)
                elif action == 'release':
                    await files.release(OWNER, ids[retained])
                    del holds['principal']
                elif action == 'cancel':
                    await queue.cancel(OWNER, queued['request_id'])
                    del holds['queued_input']
                elif action == 'edit':
                    selected = [ids[i] for i in replacement]
                    await schedules.update_schedule(OWNER, task_id, {'action_spec': _selection(selected)})
                    holds['task_input'] = (task_id, selected)
                else:
                    if action == 'archive':
                        await schedules.archive_schedule(OWNER, task_id)
                    else:
                        await schedules.delete_schedule(OWNER, task_id)
                    del holds['task_input']
                expected = {(key, kind, owner) for kind, (owner, keys) in holds.items() for key in keys}
                assert await _pins(queue.store.engine) == expected
                async with queue.store.engine.connect() as conn:
                    persistent = await conn.scalars(sa.select(Artifact.id).where(Artifact.expires_at.is_(None)))
                    assert set(persistent) == {key for key, _, _ in expected}
                for held in ids:
                    if not any(key == held for key, _, _ in expected):
                        continue
                    with pytest.raises(artifacts.ArtifactError) as blocked:
                        await files.delete(OWNER, held)
                    assert blocked.value.error_code == 'artifact_in_use'
            for key in ids:
                assert (await files.delete(OWNER, key))['deleted']
            assert await files.collect_expired(SYSTEM) == len(ids)
            async with queue.store.engine.connect() as conn:
                assert not await conn.scalar(sa.select(ContentObject.ref))


@pytest.mark.contract('semantic_artifact_handoff_recovery')
@semantic_examples
@given(shared=st.lists(st.booleans(), max_size=4), limit=st.integers(1, 4))
@example(shared=[False, True, True], limit=1)
async def test_lost_host_before_input_transfer_reaps_only_orphaned_files(shared, limit):
    with TemporaryDirectory() as root:
        async with _core(root, initialize=True) as (host, _, queue):
            files = host.artifact_service
            keep = [False, *shared, True]
            ids = [(await files.create(OWNER, 'same.txt', bytes([i])))['id'] for i in range(len(keep))]
            survivors = [key for key, held in zip(ids, keep, strict=True) if held]
            lost = await _step(host, ids, 'lost')
            live = await _step(host, survivors, 'live')
            claim = await queue.store.claim_handoff(workspace_id=OWNER.workspace_uuid, run_id=lost['run_id'])
            await queue.store.create_run(
                **{
                    key: claim[key]
                    for key in ('run_id', 'workspace_id', 'agent_id', 'runner_id', 'binding_id', 'event_id')
                },
                handoff_token=claim['claim_token'],
            )
            # The Host stops after activating the lease but before binding inputs.
            assert await files.collect_expired(SYSTEM, limit=limit) == 0
            assert len(await _pins(queue.store.engine)) == len(ids) + len(survivors)
        async with _core(root) as (host, _, queue):
            files = host.artifact_service
            engine = queue.store.engine
            async with engine.connect() as conn:
                expiry = await conn.scalar(
                    sa.select(AgentRun.execution_lease_expires_at).where(AgentRun.run_id == lost['run_id'])
                )
            await execution_lease.reconcile_execution_leases(engine, OWNER.workspace_uuid, now=expiry)
            assert (await queue.receipt(OWNER, lost['request_id']))['status'] == 'failed'
            for _ in range(0, len(ids), limit):
                assert await files.collect_expired(SYSTEM, limit=limit) == 0
            assert await _pins(engine) == {(key, 'queued_input', live['run_id']) for key in survivors}
            # Grace time applies only to files that lost their last durable holder.
            later = expiry + dt.timedelta(days=2)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(artifacts, '_now', lambda: later)
                collected = sum([await files.collect_expired(SYSTEM, limit=limit) for _ in range(0, len(ids), limit)])
                assert collected == len(ids) - len(survivors)
                async with engine.connect() as conn:
                    assert set(await conn.scalars(sa.select(Artifact.id))) == set(survivors)
                    assert set(await conn.scalars(sa.select(ContentObject.owner))) == set(survivors)
            assert await queue.process_next(EXECUTION)
            assert not await queue.process_next(EXECUTION)
            expected = [(key, bytes([i])) for i, key in enumerate(ids) if keep[i]]
            assert host.plugin_connector.reads == [(live['run_id'], expected)]
            assert not await _pins(engine)
