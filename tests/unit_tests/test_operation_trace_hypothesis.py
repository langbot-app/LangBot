"""Exercise the queued writer and offset pagination on independent SQLite files."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.operation_log import WorkspaceOperationLog
from langbot.pkg.operation_trace import service as trace
from tests.unit_tests.test_operation_trace_incremental import _PersistenceManager


@asynccontextmanager
async def trace_database():
    with TemporaryDirectory() as directory:
        engine = create_async_engine(f'sqlite+aiosqlite:///{Path(directory) / "trace.db"}')
        service = trace.WorkspaceSettingsService(
            SimpleNamespace(persistence_mgr=_PersistenceManager(engine), logger=logging.getLogger(__name__))
        )
        try:
            async with engine.begin() as connection:
                for table in (WorkspaceMetadata.__table__, WorkspaceOperationLog.__table__):
                    await connection.run_sync(table.create)
            yield service, engine
        finally:
            if service._writer_task is not None:
                service._writer_task.cancel()
                with suppress(asyncio.CancelledError):
                    await service._writer_task
            await engine.dispose()


async def record(service, ws, tag, payload, action='settings_update'):
    changes = trace.changed_fields({}, {'config': payload})
    rule = trace.ACTION_RULES_BY_ACTION[action]
    assert await service.record(
        ws,
        rule=rule,
        summary=trace.build_summary(rule, changes),
        level=1,
        resource_id=tag,
        detail=payload,
        changes=changes,
    )


workspace = st.sampled_from(('east', 'west'))
leaf = st.one_of(st.none(), st.integers(), st.text(max_size=50))
metadata = leaf
for _ in range(3):
    metadata = st.one_of(
        leaf,
        st.lists(metadata, max_size=3),
        st.dictionaries(st.sampled_from(('enabled', 'value', 'label')), metadata, max_size=3),
    )


@pytest.mark.asyncio
@scaled_settings(max_examples=15, deadline=None)
@given(extra=st.lists(workspace, max_size=8), size=st.integers(1, 4), value=metadata)
@example(extra=[], size=2, value='\ud800')
@example(extra=['west', 'east'], size=1, value='長' * 8192)
async def test_concurrent_producers_and_incremental_pages(extra, size, value):
    tenants = ['east', 'west', 'east', 'west', *extra]
    secret = 'synthetic-secret-canary'
    payload = {'nested': [{'password': secret, 'url': f'https://[bad/?token={secret}'}], 'value': value}
    async with trace_database() as (service, engine):
        expected = {'east': set(), 'west': set()}

        async def batch(prefix, tenants, action):
            requests = []
            for i, ws in enumerate(tenants):
                tag = f'{prefix}-{ws}-{i}'
                expected[ws].add(tag)
                requests.append(record(service, ws, tag, payload, action))
            await asyncio.gather(*requests)
            await service.flush_pending()

        await batch('initial', tenants, 'settings_update')
        first = await service.query_logs('east', action='settings_update', limit=1)
        initial = expected['east'].copy()
        await batch('later', reversed(tenants), 'member_invite')

        async def walk(ws, wanted, *, action=None, first_page=None):
            records = []
            # Include the first empty page and bound the loop even for a broken pager.
            for _ in range(len(wanted) + 1):
                page = first_page or await service.query_logs(ws, action=action, limit=size, offset=len(records))
                first_page = None
                assert page['offset'] == len(records)
                assert page['total'] == len(wanted)
                assert page['tampered_count'] == 0
                assert len(page['records']) == min(page['limit'], len(wanted) - len(records))
                if not page['records']:
                    break
                records.extend(page['records'])
            ids = [r['id'] for r in records]
            assert ids == sorted(set(ids), reverse=True)
            assert {r['resource_id'] for r in records} == wanted
            for r in records:
                assert r['workspace_uuid'] == ws
                assert r['detail']['value'] == ('\ufffd' if value == '\ud800' else value)
                assert r['changes'][0]['field'] == 'config'
                assert len(r['changes'][0]['after']) <= 320
                assert r['detail']['nested'][0]['password'] == trace.REDACTED_SENTINEL
                assert secret not in json.dumps([r['detail'], r['changes']])
                assert r['integrity_ok'] and r['chain_ok']
            return records

        await walk('east', initial, action='settings_update', first_page=first)
        for ws, wanted in expected.items():
            records = await walk(ws, wanted)
            assert [r['prev_hash'] for r in records] == [r['record_hash'] for r in records[1:]] + [None]
        async with engine.connect() as connection:
            raw = (
                await connection.execute(sa.select(WorkspaceOperationLog.changes, WorkspaceOperationLog.detail))
            ).all()
        assert len(raw) == sum(map(len, expected.values()))
        assert all(secret not in changes and secret not in detail for changes, detail in raw)


@pytest.mark.asyncio
@pytest.mark.parametrize('column', ['changes', 'detail'])
async def test_unreadable_stored_metadata_preserves_history(column):
    async with trace_database() as (service, engine):
        for tag in ('older', 'edited', 'newer'):
            await record(service, 'east', tag, {'ok': True})
        await service.flush_pending()
        async with engine.begin() as connection:
            await connection.execute(
                sa.update(WorkspaceOperationLog)
                .where(WorkspaceOperationLog.resource_id == 'edited')
                .values({column: '[{broken'})
            )
        page = await service.query_logs('east')
        assert [row['resource_id'] for row in page['records']] == ['newer', 'edited', 'older']
        assert page['records'][1][column] == ([] if column == 'changes' else {})
        assert page['integrity_failed_count'] == int(column == 'changes')
