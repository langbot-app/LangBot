"""A second writer can block each journal transaction without splitting the run history."""

import asyncio
import sqlite3
from time import monotonic
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.event_log_store import EventLogStore
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.agent.runner.transcript_store import TranscriptStore
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from langbot.pkg.entity.persistence.event_log import EventLog
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.transcript import Transcript
from langbot.pkg.entity.persistence.runner_state import RunnerState
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.persistence.write_admission import persistence_write_deadline


async def test_contended_writes_preserve_one_completed_history(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/history.db', connect_args={'timeout': 0.02})
    ledger, events, transcript = RunLedgerStore(engine), EventLogStore(engine), TranscriptStore(engine)
    busy = asyncio.Event()
    blocked_statements = []

    @sa.event.listens_for(engine.sync_engine, 'handle_error')
    def observed_contention(context):
        if getattr(context.original_exception, 'sqlite_errorcode', 0) & 255 == sqlite3.SQLITE_BUSY:
            blocked_statements.append(context.statement)
            busy.set()

    async def blocked(write):
        busy.clear()
        async with engine.connect() as holder:
            await holder.exec_driver_sql('BEGIN IMMEDIATE')
            task = asyncio.create_task(write)
            try:
                await asyncio.wait_for(busy.wait(), 2)
                await holder.rollback()
                return await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all,
                tables=[
                    model.__table__
                    for model in (ExecutionLeaseScope, AgentRun, AgentRunEvent, EventLog, Transcript, RunnerState)
                ],
            )
        workspace = str(uuid4())
        with persistence_write_deadline(monotonic() + 5):
            await blocked(
                ledger.create_run(run_id='r', event_id='e', runner_id='runner', binding_id=None, workspace_id=workspace)
            )
        assert 'execution_lease_scopes' in blocked_statements[0]
        async with engine.connect() as conn:
            owner = await conn.scalar(sa.select(AgentRun.execution_owner_id))
            assert owner and (
                await conn.execute(sa.select(ExecutionLeaseScope.owner_id, ExecutionLeaseScope.workspace_uuid))
            ).one() == (owner, workspace)
        with persistence_write_deadline(monotonic() + 10):
            await blocked(events.append_event('e', 'message.received', 'platform', run_id='r', conversation_id='c'))
            await blocked(transcript.append_transcript(None, 'e', 'c', 'assistant', content='delivered', run_id='r'))
            await blocked(ledger.append_event(run_id='r', sequence=None, event_type='run.completed'))
            await blocked(ledger.finalize_run(run_id='r', status='completed', usage={'tokens': 7}))

        assert (await events.get_event('e'))['run_id'] == 'r'
        items, *_ = await transcript.page_transcript('c')
        assert [(item['event_id'], item['content']) for item in items] == [('e', 'delivered')]
        history, *_ = await ledger.page_run_events(run_id='r')
        assert [(item['sequence'], item['type']) for item in history] == [(1, 'run.completed')]
        run = await ledger.get_run('r')
        assert (run['status'], run['usage']) == ('completed', {'tokens': 7})
        assert run['finished_at'] is not None
        async with engine.connect() as conn:
            assert (await conn.execute(sa.select(AgentRun.run_id))).scalars().all() == ['r']
            assert (await conn.execute(sa.select(Transcript.run_id))).scalars().all() == ['r']
        for role, content in [('user', 'latest question'), ('assistant', 'latest answer')]:
            await transcript.append_transcript(None, 'e', 'c', role, content=content)
        popped = await blocked(transcript.pop_last_turn('c', None, None, None))
        assert popped.content == 'latest question'
        items, *_ = await transcript.page_transcript('c')
        assert [item['content'] for item in items] == ['delivered']
    finally:
        await engine.dispose()
