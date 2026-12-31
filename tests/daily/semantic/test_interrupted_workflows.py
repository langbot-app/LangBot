"""Follow waits through cleanup, memory publication and a second message in the same chat."""

import asyncio
from contextlib import contextmanager
import datetime as dt
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from hypothesis import example, given, strategies as st
import pytest

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.service import workflow
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.entity.persistence import monitoring
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.workflow import flow, memory, steps
from langbot.pkg.workflow.entities import MessageContext
from langbot.pkg.workflow.runtime import WorkflowRuntime
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_scheduled_workflows import WORKSPACE, _services
from tests.unit_tests.workflow.test_loops_tables import node

pytestmark = pytest.mark.daily_semantic
CHAT = ExecutionContext(instance_uuid='instance', workspace_uuid=WORKSPACE, placement_generation=1)


def _graph(*body):
    nodes = [node('start', 'start'), *body]
    return {'nodes': nodes, 'edges': [{'from': a['id'], 'to': b['id']} for a, b in zip(nodes, nodes[1:])]}


def _delay(key, hours):
    return node(key, 'delay', amount=hours, unit='hours')


async def _message(service, key, text, **kwargs):
    return await service.execute_workflow(
        CHAT,
        key,
        trigger_type='message',
        message_context=MessageContext(message_id=text, message_content=text, sender_id='alice', platform='chat'),
        session_id='room',
        user_id='alice',
        runtime=WorkflowRuntime(CHAT),
        **kwargs,
    )


@contextmanager
def _clock(start):
    # Drive only the workflow clocks. Database and asyncio deadlines still run normally.
    class Clock(dt.datetime):
        instant = start

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

        @classmethod
        async def sleep(cls, seconds):
            cls.instant += dt.timedelta(seconds=seconds)

    with pytest.MonkeyPatch.context() as patcher:
        for module in (workflow, flow, memory):
            patcher.setattr(module, 'datetime', Clock)
        patcher.setattr(steps, 'asyncio', SimpleNamespace(sleep=Clock.sleep))
        yield Clock


@pytest.mark.contract('semantic_wait_retention')
@semantic_examples
@given(first=st.integers(13, 24), second=st.integers(13, 24), batch=st.integers(1, 3))
@example(first=24, second=20, batch=1)
async def test_monitoring_cleanup_keeps_a_live_wait_and_its_later_execution_record(first, second, batch):
    async with _services() as (service, _):
        db = service.ap.persistence_mgr
        tables = (
            monitoring.MonitoringSessionReceipt,
            monitoring.MonitoringSession,
            monitoring.MonitoringMessage,
            monitoring.MonitoringLLMCall,
            monitoring.MonitoringToolCall,
            monitoring.MonitoringEmbeddingCall,
            monitoring.MonitoringError,
            monitoring.MonitoringFeedback,
        )
        async with db.get_db_engine().begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[t.__table__ for t in tables]))
        monitor = MonitoringService(service.ap)
        graph = _graph(_delay('first', first), _delay('second', second), node('finish', 'reply', text='Ready'))
        key = await service.create_workflow(WORKSPACE, {'graph': graph})
        # A previous completed run should expire. The new run started over a day ago
        # too, but its second wait has not yet reached the 25-hour recovery boundary.
        end = dt.datetime.now(dt.timezone.utc)
        start = end - dt.timedelta(hours=first + second)
        with _clock(start - dt.timedelta(days=1)):
            old, _ = await _message(service, key, 'old', graph=_graph(node('past', 'reply', text='Done')))

        async def advance(seconds):
            await clock.sleep(seconds)
            if clock.instant == end:
                await service.fail_stale_runs(CHAT)
                await monitor.cleanup_expired_records(CHAT, retention_days=1, batch_size=batch, max_batches_per_table=4)

        with _clock(start) as clock, patch.object(steps.asyncio, 'sleep', advance):
            current, _ = await _message(service, key, 'current')
        assert await service.get_execution(CHAT, key, old) is None
        record = await service.get_execution(CHAT, key, current)
        assert record is not None and record['status'] == 'completed'
        assert [step['node_id'] for step in record['steps']] == ['start', 'first', 'second', 'finish']
        page = await monitor.get_executions(CHAT, source='workflow', include_summary=False)
        assert [(item['id'], item['status_group']) for item in page['items']] == [(current, 'completed')]


@pytest.mark.contract('semantic_wait_memory_expiry')
@semantic_examples
@given(
    zone=st.sampled_from(['UTC', 'Asia/Kathmandu', 'America/New_York', 'Australia/Lord_Howe']),
    date=st.sampled_from([dt.date(2028, 3, 11), dt.date(2028, 11, 4), dt.date(2028, 9, 30)]),
    wait=st.integers(1, 24),
    ttl=st.one_of(st.just('day'), st.integers(1, 36)),
)
@example(zone='UTC', date=dt.date(2028, 3, 11), wait=2, ttl=1)
@example(zone='America/New_York', date=dt.date(2028, 11, 4), wait=2, ttl='day')
async def test_memory_written_after_a_wait_lives_until_its_own_deadline(zone, date, wait, ttl):
    local = ZoneInfo(zone)
    start = dt.datetime.combine(date, dt.time(23, 30), local).astimezone(dt.timezone.utc)
    written = start + dt.timedelta(hours=wait)
    if ttl == 'day':
        tomorrow = written.astimezone(local).date() + dt.timedelta(days=1)
        deadline = dt.datetime.combine(tomorrow, dt.time(), local).astimezone(dt.timezone.utc)
    else:
        deadline = written + dt.timedelta(hours=ttl)
    graph = _graph(
        _delay('wait', wait),
        node('save', 'remember', scope='user', items=[{'key': 'phase', 'value': 'ready'}], expires=ttl),
    )
    async with _services() as (service, _):
        key = await service.create_workflow(WORKSPACE, {'graph': graph, 'timezone': zone})
        with _clock(start) as clock:
            await _message(service, key, 'publish')
            assert clock.instant == written
            for when, expected in (
                (written, 'ready'),
                (deadline - dt.timedelta(microseconds=1), 'ready'),
                (deadline, None),
            ):
                clock.instant = when
                reader = memory.RunMemory(service.ap.persistence_mgr, WORKSPACE, key, 'chat', 'alice', None)
                assert (await reader.read('user')).get('phase') == expected


@pytest.mark.contract('semantic_wait_interleaving')
@semantic_examples
@given(before=st.integers(1, 11), other=st.integers(1, 12), after=st.integers(1, 13), cancel=st.booleans())
@example(before=1, other=2, after=4, cancel=True)
@example(before=1, other=2, after=4, cancel=False)
async def test_wait_releases_the_chat_and_cancellation_keeps_only_committed_memory(before, other, after, cancel):
    def add(key, amount):
        return node(key, 'remember', scope='session', items=[{'key': 'count', 'op': 'increment', 'value': amount}])

    graph = _graph(add('begin', before), _delay('idle', 1), add('finish', after))
    async with _services() as (service, _):
        key = await service.create_workflow(WORKSPACE, {'graph': graph})
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def pause(seconds):
            waiting.set()
            await release.wait()

        with patch.object(steps, 'asyncio', SimpleNamespace(sleep=pause)):
            first = asyncio.create_task(_message(service, key, 'first'))
            barrier = asyncio.create_task(waiting.wait())
            try:
                async with asyncio.timeout(10):
                    await asyncio.wait([barrier, first], return_when=asyncio.FIRST_COMPLETED)
                    if first.done():
                        await first
                        pytest.fail('first run did not wait')
                    second, _ = await _message(service, key, 'second', graph=_graph(add('middle', other)))
                    record = await service.get_execution(CHAT, key, second)
                    assert record['steps'][-1]['outputs']['value']['count'] == before + other
                    if cancel:
                        first.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await first
                    else:
                        release.set()
                        await first
            finally:
                release.set()
                for task in (barrier, first):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(barrier, first, return_exceptions=True)

        # A new service instance must observe the actual committed prefix and accept another message.
        restarted = workflow.WorkflowService(service.ap)
        final, _ = await _message(restarted, key, 'third', graph=_graph(add('read', 0)))
        saved = await restarted.get_execution(CHAT, key, final)
        assert saved['steps'][-1]['outputs']['value']['count'] == before + other + (0 if cancel else after)
        page = await restarted.get_executions(CHAT, key)
        statuses = {item['input_text']: item['status'] for item in page['executions']}
        assert statuses == {'first': 'failed' if cancel else 'completed', 'second': 'completed', 'third': 'completed'}
