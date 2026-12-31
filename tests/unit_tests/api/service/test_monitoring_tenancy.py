from __future__ import annotations

import asyncio
import contextlib
import datetime
import contextvars
from types import SimpleNamespace

import pytest
import sqlalchemy
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.monitoring import MonitoringLLMCall, MonitoringMessage
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.mgr import PersistenceManager


pytestmark = pytest.mark.asyncio

WORKSPACE_A = '00000000-0000-0000-0000-00000000000a'
WORKSPACE_B = '00000000-0000-0000-0000-00000000000b'


def _context(workspace_uuid: str) -> ExecutionContext:
    return ExecutionContext(
        instance_uuid='instance',
        workspace_uuid=workspace_uuid,
        placement_generation=3,
        bot_uuid='same-bot',
        pipeline_uuid='same-pipeline',
    )


class _PersistenceManager:
    reclaim_storage = PersistenceManager.reclaim_storage

    def __init__(self, engine):
        self.engine = engine
        self.active_transaction = contextvars.ContextVar('monitoring-test-transaction', default=None)

    def tenant_uow(self, workspace, *, operation=None):
        from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork

        return TenantUnitOfWork(self.engine, workspace, active_transaction=self.active_transaction)

    tenant_scope = contextlib.nullcontext
    tenant_write_uow = tenant_uow

    async def execute_async(self, *args, **kwargs):
        async with self.engine.connect() as connection:
            result = await connection.execute(*args, **kwargs)
            await connection.commit()
            return result

    def get_db_engine(self):
        return self.engine

    @staticmethod
    def serialize_model(model, data, masked_columns=None):
        return {
            column.name: (
                getattr(data, column.name).isoformat()
                if isinstance(getattr(data, column.name), datetime.datetime)
                else getattr(data, column.name)
            )
            for column in model.__table__.columns
            if column.name not in (masked_columns or [])
        }


@pytest.fixture
async def service(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "monitoring.db"}')
    async with engine.begin() as connection:
        await connection.exec_driver_sql('PRAGMA auto_vacuum=INCREMENTAL')
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(
            sqlalchemy.insert(Workspace),
            [
                {
                    'uuid': WORKSPACE_A,
                    'instance_uuid': 'instance',
                    'name': 'A',
                    'slug': 'a',
                    'source': 'cloud_projection',
                },
                {
                    'uuid': WORKSPACE_B,
                    'instance_uuid': 'instance',
                    'name': 'B',
                    'slug': 'b',
                    'source': 'cloud_projection',
                },
            ],
        )
    application = SimpleNamespace(
        persistence_mgr=_PersistenceManager(engine),
        instance_config=SimpleNamespace(data={'database': {'use': 'sqlite'}}),
    )
    yield MonitoringService(application)
    await engine.dispose()


async def _record_message(service, context, content, **kwargs):
    return await service.record_message(
        context,
        bot_id='same-bot',
        bot_name='Same Bot',
        pipeline_id='same-pipeline',
        pipeline_name='Same Pipeline',
        message_content=content,
        session_id='same-session',
        **kwargs,
    )


@pytest.fixture
def queued_service(service):
    from langbot.pkg.persistence.write_admission import enable_sqlite_write_queue

    engine = service.ap.persistence_mgr.get_db_engine()
    enable_sqlite_write_queue(engine, separate_status=True)
    manager = PersistenceManager(service.ap)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    service.ap.persistence_mgr = manager
    return service


async def test_pending_registration_does_not_hold_the_message_writer(queued_service, monkeypatch):
    from langbot.pkg.persistence.tenant_uow import CrossScopeTransactionError
    from langbot.pkg.utils import execution_lease
    from langbot.pkg.utils.inflight import inflight_hub

    manager = queued_service.ap.persistence_mgr
    register = execution_lease.register_execution_scope
    started, release = asyncio.Event(), asyncio.Event()
    registrations, notified = [], []

    async def pause(engine, workspace):
        registrations.append((workspace, manager.current_session()))
        started.set()
        await release.wait()
        await register(engine, workspace)

    monkeypatch.setattr(execution_lease, '_scope_written_at', {})
    monkeypatch.setattr(execution_lease, '_scope_used_at', {})
    monkeypatch.setattr(execution_lease, 'register_execution_scope', pause)
    monkeypatch.setattr(inflight_hub, 'notify', notified.append)
    ctx = _context(WORKSPACE_A)
    pending = asyncio.create_task(_record_message(queued_service, ctx, 'waiting', status='pending'))
    try:
        async with asyncio.timeout(5):
            await started.wait()
            await _record_message(queued_service, _context(WORKSPACE_B), 'independent')
        assert notified == [WORKSPACE_B]
    finally:
        release.set()
        await pending
    assert notified == [WORKSPACE_B, WORKSPACE_A]
    async with manager.tenant_scope(WORKSPACE_B):
        with pytest.raises(CrossScopeTransactionError):
            await _record_message(queued_service, ctx, 'wrong scope', status='pending')
    assert registrations == [(WORKSPACE_A, None)]


async def test_persistent_media_message_and_summary_share_commit(queued_service, monkeypatch):
    from langbot.pkg.entity.persistence.content import ContentObject
    from langbot.pkg.entity.persistence.monitoring import MonitoringSession, MonitoringSessionReceipt
    from langbot.pkg.persistence.session_summary_writer import SessionSummaryWriter
    from langbot.pkg.storage.content import ContentStore
    from langbot.pkg.storage.media import MediaCache
    from langbot.pkg.utils.inflight import inflight_hub

    app = queued_service.ap
    app.storage_mgr = SimpleNamespace(persistent_content=True, content_store=ContentStore(app))
    app.storage_mgr.media_cache = MediaCache(app, app.storage_mgr)
    notified = []
    monkeypatch.setattr(inflight_hub, 'notify', notified.append)
    content = [{'type': 'Image', 'base64': 'data:image/png;base64,dGlueQ=='}]
    original = SessionSummaryWriter.apply_once

    async def fail_after_projection(self, session, change):
        await original(self, session, change)
        assert await session.scalar(sqlalchemy.select(ContentObject.value)) == b'tiny'
        raise RuntimeError('rollback summary')

    with monkeypatch.context() as patch:
        patch.setattr(SessionSummaryWriter, 'apply_once', fail_after_projection)
        with pytest.raises(RuntimeError, match='rollback summary'):
            await _record_message(queued_service, _context(WORKSPACE_A), content)
    assert not notified
    async with app.persistence_mgr.get_db_engine().connect() as connection:
        for table in (ContentObject, MonitoringMessage, MonitoringSession, MonitoringSessionReceipt):
            assert await connection.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(table)) == 0

    await _record_message(queued_service, _context(WORKSPACE_A), content)
    assert notified == [WORKSPACE_A]
    async with app.persistence_mgr.get_db_engine().connect() as connection:
        assert await connection.scalar(sqlalchemy.select(ContentObject.value)) == b'tiny'
        assert await connection.scalar(sqlalchemy.select(MonitoringSession.message_count)) == 1
        body = await connection.scalar(sqlalchemy.select(MonitoringMessage.message_content))
        assert '/api/v1/files/media/' in body and 'dGlueQ==' not in body


@pytest.mark.parametrize('field', ['content', 'variables'])
async def test_message_insert_retains_payload_validation(queued_service, field):
    fields = {'content': 'ok', field: 'langbot-resource://' + WORKSPACE_A}
    with pytest.raises(sqlalchemy.exc.StatementError, match='Internal resource references'):
        await _record_message(queued_service, _context(WORKSPACE_A), **fields)


async def test_monitoring_write_without_execution_context_fails_closed(service):
    with pytest.raises(WorkspaceRequiredError):
        await _record_message(service, None, 'unscoped')


async def test_same_session_and_resource_ids_do_not_collide(service):
    context_a = _context(WORKSPACE_A)
    context_b = _context(WORKSPACE_B)
    message_a = await _record_message(service, context_a, 'tenant-a')
    message_b = await _record_message(service, context_b, 'tenant-b')

    messages_a, total_a = await service.get_messages(context_a)
    messages_b, total_b = await service.get_messages(context_b)
    assert total_a == total_b == 1
    assert messages_a[0]['message_content'] == 'tenant-a'
    assert messages_b[0]['message_content'] == 'tenant-b'
    assert (await service.get_message_details(context_b, message_a))['found'] is False
    assert (await service.get_message_details(context_a, message_b))['found'] is False


@pytest.mark.parametrize('bot_ids', [None, ['same-bot']])
async def test_session_search_matches_user_id_or_name_within_workspace(service, bot_ids):
    context_a = _context(WORKSPACE_A)
    context_b = _context(WORKSPACE_B)
    fixtures = [
        (context_a, 'session-id-match', 'customer-42', 'Alice'),
        (context_a, 'session-name-match', 'customer-99', 'Bob Alice Cooper'),
        (context_a, 'session-no-match', 'customer-7', 'Bob'),
        (context_b, 'session-other-workspace', 'customer-42', 'Alice'),
    ]
    for context, session_id, user_id, user_name in fixtures:
        await service.record_message(
            context,
            message_content='hello',
            session_id=session_id,
            bot_id='same-bot',
            bot_name='Same Bot',
            pipeline_id='same-pipeline',
            pipeline_name='Same Pipeline',
            user_id=user_id,
            user_name=user_name,
        )

    by_id, id_total = await service.get_sessions(context_a, bot_ids=bot_ids, user_query='customer-42')
    by_name, name_total = await service.get_sessions(context_a, bot_ids=bot_ids, user_query='alice')

    assert id_total == 1
    assert [session['session_id'] for session in by_id] == ['session-id-match']
    assert name_total == 2
    assert {session['session_id'] for session in by_name} == {
        'session-id-match',
        'session-name-match',
    }


@pytest.mark.parametrize('separator', ['_', '%', '\\', '/', '\\%', '/_'])
async def test_session_search_treats_sender_punctuation_literally(service, separator):
    context = _context(WORKSPACE_A)
    match = f'prefix-Ab{separator}Cd-suffix'
    near = f'Ab{separator[:-1]}XCd'
    for identity, user_id, user_name in [
        ('by-id', match, None),
        ('by-name', 'guest', match),
        ('different-id', near, 'Alice'),
        ('different-name', 'other', near),
        ('missing-character', 'AbCd', 'AbCd'),
    ]:
        await service.record_message(
            context,
            bot_id='same-bot',
            bot_name='Same Bot',
            pipeline_id='same-pipeline',
            pipeline_name='Same Pipeline',
            session_id=identity,
            message_content='hello',
            user_id=user_id,
            user_name=user_name,
        )

    query = f'  aB{separator}cD  '
    rows, total = await service.get_sessions(context, user_query=query)
    assert total == 2
    assert {row['session_id'] for row in rows} == {'by-id', 'by-name'}
    assert await service.get_sessions(context, user_query=query, offset=2) == ([], 2)


async def test_tool_call_inherits_context_from_connection_message_row(service):
    context = _context(WORKSPACE_A)
    message_id = await _record_message(service, context, 'tool context')

    await service.record_tool_call(
        context,
        tool_name='search',
        tool_source='native',
        duration=12,
        message_id=message_id,
    )

    tool_calls, total = await service.get_tool_calls(context)
    assert total == 1
    assert tool_calls[0]['bot_id'] == 'same-bot'
    assert tool_calls[0]['pipeline_id'] == 'same-pipeline'
    assert tool_calls[0]['session_id'] == 'same-session'
    assert tool_calls[0]['message_id'] == message_id


async def test_feedback_upsert_and_cancel_are_workspace_scoped(service):
    context_a = _context(WORKSPACE_A)
    context_b = _context(WORKSPACE_B)
    await service.record_feedback(context_a, feedback_id='same-feedback', feedback_type=1)
    await service.record_feedback(context_b, feedback_id='same-feedback', feedback_type=2)

    stats_a = await service.get_feedback_stats(context_a)
    stats_b = await service.get_feedback_stats(context_b)
    assert stats_a['total_likes'] == 1
    assert stats_a['total_dislikes'] == 0
    assert stats_b['total_likes'] == 0
    assert stats_b['total_dislikes'] == 1

    await service.record_feedback(context_a, feedback_id='same-feedback', feedback_type=3)
    assert (await service.get_feedback_stats(context_a))['total_feedback'] == 0
    assert (await service.get_feedback_stats(context_b))['total_feedback'] == 1


@pytest.mark.parametrize('link', ['direct', 'platform', 'collision', 'unmapped'])
async def test_feedback_filters_follow_the_monitoring_record_of_the_answer(service, link):
    ctx = _context(WORKSPACE_A)
    source = await _record_message(service, ctx, 'rated')
    failed = await _record_message(service, ctx, 'unrelated', status='error')
    # Web widgets carry a per-conversation bubble number and a separate monitoring ID.
    message_id = {'direct': source, 'platform': '2', 'collision': failed, 'unmapped': source}[link]
    stream_id = {'direct': None, 'platform': source, 'collision': source, 'unmapped': 'native-stream'}[link]
    await service.record_feedback(ctx, 'vote', 1, bot_id='same-bot', message_id=message_id, stream_id=stream_id)

    for filters in (
        {'execution_statuses': ['completed']},
        {'mode': 'real'},
        {'pipeline_ids': ['same-pipeline']},
    ):
        page, total = await service.get_feedback_list(ctx, **filters)
        assert total == 1 and [r['feedback_id'] for r in page] == ['vote']
        assert (await service.get_feedback_stats(ctx, **filters))['total_likes'] == 1
    assert (await service.get_feedback_list(ctx, execution_statuses=['failed'])) == ([], 0)
    [exported] = await service.export_feedback(ctx, pipeline_ids=['same-pipeline'])
    assert (exported['message_id'], exported['stream_id']) == (message_id, stream_id)


async def test_stream_feedback_cannot_link_a_different_workspace_or_bot(service):
    ctx = _context(WORKSPACE_A)
    local = await _record_message(service, ctx, 'local')
    foreign = await _record_message(service, _context(WORKSPACE_B), 'other')
    await service.record_feedback(ctx, 'foreign', 1, bot_id='same-bot', stream_id=foreign)
    await service.record_feedback(ctx, 'other-bot', 2, bot_id='second-bot', stream_id=local)
    assert (await service.get_feedback_stats(ctx))['total_feedback'] == 2
    assert (await service.get_feedback_list(ctx, mode='real')) == ([], 0)
    assert await service.export_feedback(ctx, pipeline_ids=['same-pipeline']) == []


async def test_monitoring_queries_and_detail_views_are_strictly_bounded(service):
    context = _context(WORKSPACE_A)
    service.ap.instance_config.data['monitoring'] = {
        'query_limits': {
            'page_rows': 2,
            'export_rows': 2,
            'detail_rows': 2,
            'timeseries_buckets': 2,
            'max_offset': 10,
        }
    }
    message_ids = [await _record_message(service, context, f'message-{index}') for index in range(4)]
    for index in range(3):
        await service.record_llm_call(
            context,
            bot_id='same-bot',
            bot_name='Same Bot',
            pipeline_id='same-pipeline',
            pipeline_name='Same Pipeline',
            session_id='same-session',
            model_name='model',
            input_tokens=1,
            output_tokens=2,
            duration=10,
            message_id=message_ids[0],
        )
        await service.record_tool_call(
            context,
            tool_name=f'tool-{index}',
            tool_source='native',
            duration=5,
            session_id='same-session',
            message_id=message_ids[0],
        )
        await service.record_error(
            context,
            bot_id='same-bot',
            bot_name='Same Bot',
            pipeline_id='same-pipeline',
            pipeline_name='Same Pipeline',
            error_type='Failure',
            error_message=f'error-{index}',
            session_id='same-session',
            message_id=message_ids[0],
        )

    page, total = await service.get_messages(context, limit=100000, offset=-5)
    exported = await service.export_messages(context, limit=100000)
    session_detail = await service.get_session_analysis(context, 'same-session')
    message_detail = await service.get_message_details(context, message_ids[0])

    assert total == 4
    assert len(page) == 2
    assert len(exported) == 2
    assert session_detail['message_stats']['total'] == 4
    assert session_detail['llm_stats']['total_calls'] == 3
    assert session_detail['tool_stats']['total_calls'] == 3
    assert len(session_detail['tool_calls']) == 2
    assert len(session_detail['errors']) == 2
    assert session_detail['detail_truncated'] == {
        'tool_calls': True,
        'errors': True,
    }
    assert message_detail['llm_stats']['total_calls'] == 3
    assert len(message_detail['llm_calls']) == 2
    assert len(message_detail['errors']) == 2
    assert message_detail['detail_truncated'] == {
        'llm_calls': True,
        'errors': True,
    }

    service.ap.instance_config.data['monitoring']['query_limits'] = {
        'page_rows': 999999,
        'export_rows': 999999,
        'detail_rows': 999999,
        'timeseries_buckets': 999999,
        'max_offset': 99999999,
    }
    assert service.normalize_page_window(999999, 99999999) == (5000, 10000000)
    assert service.normalize_export_limit(999999) == 50000
    assert service._detail_limit() == 10000
    assert service._timeseries_bucket_limit() == 10000


async def test_token_statistics_aggregate_and_limit_groups_in_database(service):
    context = _context(WORKSPACE_A)
    service.ap.instance_config.data['monitoring'] = {
        'query_limits': {
            'page_rows': 1,
            'timeseries_buckets': 2,
        }
    }
    first_hour = datetime.datetime(2026, 7, 28, 10, 0)
    rows = [
        {
            'id': f'llm-{index}',
            'workspace_uuid': WORKSPACE_A,
            'timestamp': first_hour + datetime.timedelta(hours=hour, minutes=index),
            'model_name': model,
            'input_tokens': input_tokens,
            'output_tokens': output_tokens,
            'total_tokens': input_tokens + output_tokens,
            'duration': 100,
            'cost': 0.01,
            'status': 'success',
            'bot_id': 'same-bot',
            'bot_name': 'Same Bot',
            'pipeline_id': 'same-pipeline',
            'pipeline_name': 'Same Pipeline',
            'session_id': 'same-session',
        }
        for index, (hour, model, input_tokens, output_tokens) in enumerate(
            [
                (0, 'small-model', 1, 2),
                (1, 'large-model', 3, 4),
                (2, 'large-model', 5, 6),
                (2, 'large-model', 7, 8),
            ]
        )
    ]
    await service.ap.persistence_mgr.execute_async(sqlalchemy.insert(MonitoringLLMCall), rows)

    stats = await service.get_token_statistics(context, bucket='hour')

    assert stats['summary']['total_calls'] == 4
    assert stats['summary']['total_tokens'] == 36
    assert stats['by_model_truncated'] is True
    assert [model['model_name'] for model in stats['by_model']] == ['large-model']
    assert stats['timeseries_truncated'] is True
    assert stats['timeseries'] == [
        {
            'bucket': '2026-07-28 11:00',
            'input_tokens': 3,
            'output_tokens': 4,
            'total_tokens': 7,
            'calls': 1,
        },
        {
            'bucket': '2026-07-28 12:00',
            'input_tokens': 12,
            'output_tokens': 14,
            'total_tokens': 26,
            'calls': 2,
        },
    ]


async def test_cleanup_deletes_bounded_batches_without_exclusive_sqlite_maintenance(tmp_path):
    engine = create_async_engine(
        f'sqlite+aiosqlite:///{tmp_path / "monitoring-cleanup.db"}',
        connect_args={'timeout': 0.1},
    )
    application = SimpleNamespace(
        instance_config=SimpleNamespace(data={'database': {'use': 'sqlite'}}),
    )
    manager = PersistenceManager(application)
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    application.persistence_mgr = manager
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql('PRAGMA auto_vacuum=INCREMENTAL')
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(
                sqlalchemy.insert(Workspace).values(
                    uuid=WORKSPACE_A,
                    instance_uuid='instance',
                    name='A',
                    slug='a',
                    source='cloud_projection',
                )
            )
            await connection.execute(
                sqlalchemy.insert(MonitoringMessage),
                [
                    {
                        'id': f'expired-message-{index}',
                        'workspace_uuid': WORKSPACE_A,
                        'timestamp': datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
                        - datetime.timedelta(days=30),
                        'bot_id': 'bot',
                        'bot_name': 'Bot',
                        'pipeline_id': 'pipeline',
                        'pipeline_name': 'Pipeline',
                        'message_content': 'expired',
                        'session_id': 'session',
                        'status': 'success',
                        'level': 'info',
                    }
                    for index in range(5)
                ],
            )

        statements = []

        @sqlalchemy.event.listens_for(engine.sync_engine, 'before_cursor_execute')
        def capture_statement(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement.strip().upper())

        deleted = await MonitoringService(application).cleanup_expired_records(
            _context(WORKSPACE_A),
            retention_days=1,
            batch_size=2,
            max_batches_per_table=1,
        )

        assert deleted['monitoring_messages'] == 2
        async with engine.connect() as connection:
            remaining = await connection.scalar(
                sqlalchemy.select(sqlalchemy.func.count()).select_from(MonitoringMessage)
            )
        assert remaining == 3
        assert 'PRAGMA FREELIST_COUNT' in statements
        assert not any(statement.startswith(('VACUUM', 'PRAGMA WAL_CHECKPOINT')) for statement in statements)
    finally:
        await engine.dispose()


async def test_cleanup_preserves_live_workflow_history_until_the_run_finishes(service):
    from langbot.pkg.entity.persistence.workflow import WorkflowExecution as Run, WorkflowExecutionStep as Step

    manager = service.ap.persistence_mgr
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    # A second Wait keeps the original execution live beyond the one-day cutoff.
    for key, workspace, age, status in (
        ('waiting', WORKSPACE_A, 48, 'running'),
        ('old', WORKSPACE_A, 36, 'completed'),
        ('recent', WORKSPACE_A, 1, 'completed'),
        ('other', WORKSPACE_B, 40, 'failed'),
    ):
        started = now - datetime.timedelta(hours=age)
        await manager.execute_async(
            sqlalchemy.insert(Run).values(
                uuid=key,
                workspace_uuid=workspace,
                workflow_uuid='wf',
                trigger='message',
                status=status,
                session_id='room',
                input_text='hello',
                started_at=started,
                last_wait_at=now - datetime.timedelta(hours=20) if key == 'waiting' else None,
                finished_at=None if key == 'waiting' else started,
            )
        )
        await manager.execute_async(
            sqlalchemy.insert(Step).values(
                execution_uuid=key,
                workspace_uuid=workspace,
                seq=1,
                node_id='start',
                node_type='start',
                node_name='Start',
                inputs='{}',
                outputs='{}',
                status='completed',
                started_at=started,
            )
        )

    async def clean_and_check(expected):
        counts = await service.cleanup_expired_records(_context(WORKSPACE_A), 1, batch_size=1, max_batches_per_table=1)
        assert counts['workflow_executions'] == counts['workflow_execution_steps'] == 1
        for column in (Run.uuid, Step.execution_uuid):
            assert set((await manager.execute_async(sqlalchemy.select(column))).scalars()) == expected

    await clean_and_check({'waiting', 'recent', 'other'})
    await manager.execute_async(
        sqlalchemy.update(Run).where(Run.uuid == 'waiting').values(status='completed', finished_at=now)
    )
    await clean_and_check({'recent', 'other'})


async def test_cloud_cleanup_uses_plan_retention_and_isolates_workspaces(service):
    from unittest.mock import AsyncMock

    service.ap.deployment = SimpleNamespace(mode='cloud')
    service.ap.entitlement_resolver = SimpleNamespace(
        resolve=AsyncMock(return_value=SimpleNamespace(limits={'chat_history.retention_days': 7}))
    )
    old = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(days=10)
    for workspace in (WORKSPACE_A, WORKSPACE_B):
        await service.ap.persistence_mgr.execute_async(
            sqlalchemy.insert(MonitoringMessage).values(
                id=f'policy-{workspace}',
                workspace_uuid=workspace,
                timestamp=old,
                bot_id='bot',
                bot_name='Bot',
                pipeline_id='pipeline',
                pipeline_name='Pipeline',
                message_content='history',
                session_id='session',
                status='success',
                level='info',
            )
        )
    deleted = await service.cleanup_expired_records(_context(WORKSPACE_A), retention_days=90)
    assert deleted['monitoring_messages'] == 1
    rows = await service.ap.persistence_mgr.execute_async(sqlalchemy.select(MonitoringMessage.workspace_uuid))
    assert rows.scalars().all() == [WORKSPACE_B]
