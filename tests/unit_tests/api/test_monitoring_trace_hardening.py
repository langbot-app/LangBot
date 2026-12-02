"""Monitoring and governance regressions using fixed times and local SQLite."""

import datetime
import json
import logging
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from werkzeug.exceptions import BadRequest

from langbot.pkg.api.http.controller.groups.monitoring import parse_iso_datetime
from langbot.pkg.api.http.service import monitoring
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.monitoring import (
    MonitoringEmbeddingCall,
    MonitoringError,
    MonitoringFeedback,
    MonitoringLLMCall,
    MonitoringMessage,
    MonitoringSession,
    MonitoringToolCall,
)
from langbot.pkg.entity.persistence.operation_log import WorkspaceOperationLog as Log
from langbot.pkg.operation_trace import service as trace
from langbot.pkg.operation_trace.routes import _parse_timestamp
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.persistence.tenant_uow import CrossScopeTransactionError


STAMP = datetime.datetime(2026, 1, 5, 12)


@pytest.fixture
def database():
    engine = sa.create_engine('sqlite://')
    try:
        with engine.begin() as connection:
            models = (
                MonitoringMessage,
                MonitoringSession,
                MonitoringLLMCall,
                MonitoringEmbeddingCall,
                MonitoringToolCall,
                MonitoringError,
                MonitoringFeedback,
                AgentRun,
                Log,
            )
            for model in models:
                model.__table__.create(connection)

            async def execute(statement):
                return connection.execute(statement)

            app = SimpleNamespace(
                persistence_mgr=SimpleNamespace(
                    execute_async=execute,
                    get_db_engine=lambda: engine,
                    serialize_model=lambda model, row: dict(row._mapping),
                ),
                logger=logging.getLogger(__name__),
            )
            yield app, connection
    finally:
        engine.dispose()


def test_window_parsing_contracts():
    assert parse_iso_datetime('') is None
    with pytest.raises(BadRequest):
        parse_iso_datetime('invalid')
    assert _parse_timestamp('  ') is None
    assert _parse_timestamp('invalid') is None
    assert _parse_timestamp('2026-01-05T13:00:00+01:00') == STAMP


async def test_overview_uses_bot_and_session_for_execution_membership(database):
    app, db = database
    service = monitoring.MonitoringService(app)
    for bot in ('pipeline-bot', 'agent-bot', 'unrelated'):
        db.execute(
            sa.insert(MonitoringSession).values(
                workspace_uuid='a',
                bot_id=bot,
                bot_name=bot,
                session_id='shared',
                pipeline_id='p',
                pipeline_name='P',
                start_time=STAMP,
                last_activity=STAMP,
            )
        )
    db.execute(
        sa.insert(MonitoringMessage).values(
            workspace_uuid='a',
            bot_id='pipeline-bot',
            bot_name='Bot',
            session_id='shared',
            pipeline_id='p',
            pipeline_name='P',
            id='root',
            message_content='hello',
            status='error',
            role='user',
            level='error',
            timestamp=STAMP,
        )
    )
    for workspace, bot in [('a', 'agent-bot'), ('b', 'unrelated')]:
        db.execute(
            sa.insert(AgentRun).values(
                run_id=workspace,
                workspace_id=workspace,
                bot_id=bot,
                runner_id='runner',
                conversation_id='shared',
                status='timeout',
                created_at=STAMP,
            )
        )
    overview = await service.get_overview_metrics('a', execution_statuses=['failed'])
    assert overview['active_sessions'] == 2
    assert overview['total_messages'] == 1
    assert overview['success_rate'] == 0
    assert (await service.get_overview_metrics('a', execution_statuses=['completed']))['active_sessions'] == 0


def test_latency_uses_nearest_rank():
    assert monitoring._percentile_ms([], 0.95) is None
    assert monitoring._percentile_ms(list(range(1, 12)), 0.95) == 11


async def test_token_rollups_scope_status_and_inclusive_window(database):
    app, db = database
    service = monitoring.MonitoringService(app)
    hour = datetime.timedelta(hours=1)
    for i, (workspace, stamp, status, model, tokens) in enumerate(
        [
            ('a', STAMP, 'success', 'm', 3),
            ('a', STAMP + hour, 'error', 'm', 50),
            ('a', STAMP + hour, 'success', 'z', 0),
            ('b', STAMP, 'success', 'm', 90),
            ('a', STAMP - hour, 'success', 'm', 80),
            ('a', STAMP + 2 * hour, 'success', 'm', 70),
        ]
    ):
        db.execute(
            sa.insert(MonitoringLLMCall).values(
                id=str(i),
                workspace_uuid=workspace,
                bot_id='bot',
                bot_name='Bot',
                pipeline_id='pipeline',
                pipeline_name='Pipeline',
                session_id='same-session',
                timestamp=stamp,
                model_name=model,
                input_tokens=tokens,
                output_tokens=tokens * 2,
                total_tokens=tokens * 3,
                duration=200 if status == 'error' else 50,
                cost=1.0,
                status=status,
            )
        )
    result = await service.get_token_statistics('a', start_time=STAMP, end_time=STAMP + hour)
    assert result['summary'] == {
        'total_calls': 3,
        'success_calls': 2,
        'error_calls': 1,
        'total_input_tokens': 3,
        'total_output_tokens': 6,
        'total_tokens': 9,
        'total_cost': 3.0,
        'avg_tokens_per_call': 3,
        'avg_duration_ms': 100,
        'avg_tokens_per_second': 20.0,
        'zero_token_success_calls': 1,
    }
    assert [
        (r['model_name'], r['calls'], r['error_calls'], r['input_tokens'], r['output_tokens'], r['total_tokens'])
        for r in result['by_model']
    ] == [('m', 2, 1, 3, 6, 9), ('z', 1, 0, 0, 0, 0)]
    assert result['timeseries'] == [
        {'bucket': '2026-01-05 12:00', 'calls': 1, 'input_tokens': 3, 'output_tokens': 6, 'total_tokens': 9},
        {'bucket': '2026-01-05 13:00', 'calls': 2, 'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0},
    ]
    empty = await service.get_token_statistics('a', start_time=STAMP + hour, end_time=STAMP)
    assert empty['summary']['total_calls'] == empty['summary']['total_tokens'] == 0
    assert empty['by_model'] == empty['timeseries'] == []


@pytest.mark.parametrize(
    ('raw', 'limit', 'expected'),
    [
        ('not json', 3, 'not'),
        ('{ "name": "unchanged" }', 8, '{ "name"'),
        ('[{"text":"  "},{"text":"  一二  "},{"child":{"text":" 三四 "}}]', 3, '一二 '),
        ('[{"text":"ab"},{"text":" cd "}]', 4, 'ab c'),
        ('{"text":"abc"}', 3, 'abc'),
    ],
)
def test_preview_keeps_wire_prefix_and_whitespace(raw, limit, expected):
    assert monitoring._message_preview(raw, limit) == expected


def test_structured_preview_preserves_fallback_and_stops_at_prefix():
    class UnreadTail(dict):
        def items(self):
            pytest.fail('Preview traversed content past the requested prefix')

    assert monitoring._parsed_message_preview([{'text': 'x' * 200}, UnreadTail()], 200) == 'x' * 200
    assert monitoring._parsed_message_preview({'label': '中文'}, 200) == '{"label": "中文"}'


@pytest.mark.parametrize(
    ('method', 'model', 'extra'),
    [
        ('get_messages', MonitoringMessage, {'message_content': 'hi', 'level': 'info'}),
        (
            'get_llm_calls',
            MonitoringLLMCall,
            {'model_name': 'm', 'input_tokens': 1, 'output_tokens': 2, 'total_tokens': 3},
        ),
        (
            'get_embedding_calls',
            MonitoringEmbeddingCall,
            {'model_name': 'm', 'prompt_tokens': 1, 'total_tokens': 1, 'input_count': 1},
        ),
        ('get_tool_calls', MonitoringToolCall, {'tool_name': 't', 'tool_source': 'native'}),
        ('get_errors', MonitoringError, {'error_type': 'test', 'error_message': 'test'}),
        ('get_feedback_list', MonitoringFeedback, {'feedback_type': 1}),
    ],
)
async def test_equal_timestamp_pages_use_stable_ids(database, method, model, extra):
    app, db = database
    app.instance_config = SimpleNamespace(data={'monitoring': {'query_limits': {'page_rows': 2}}})
    shared = dict(
        timestamp=STAMP,
        bot_id='bot',
        bot_name='Bot',
        pipeline_id='p',
        pipeline_name='P',
        session_id='s',
        status='success',
        duration=1,
    )
    for rid, workspace in [('m', 'a'), ('z', 'a'), ('a', 'a'), ('zz', 'b')]:
        values = {key: value for key, value in shared.items() if key in model.__table__.columns}
        if model is MonitoringFeedback:
            values['feedback_id'] = rid
        db.execute(sa.insert(model).values(**values, **extra, id=rid, workspace_uuid=workspace))
    read_page = getattr(monitoring.MonitoringService(app), method)
    first, total = await read_page('a', limit=100, offset=-1)
    second, second_total = await read_page('a', limit=100, offset=2)
    assert total == second_total == 3
    assert [row['id'] for row in first] == ['z', 'm']
    assert [row['id'] for row in second] == ['a']


def test_page_limits_follow_configuration_and_hard_caps():
    app = SimpleNamespace(instance_config=SimpleNamespace(data={'monitoring': {'query_limits': {'page_rows': 2}}}))
    service = monitoring.MonitoringService(app)
    assert service.normalize_page_window(-9, -1) == (1, 0)
    assert service.normalize_page_window(10000, 10**30) == (2, 1000000)
    assert service.normalize_page_window('invalid', None) == (2, 0)
    assert service.normalize_export_limit(10**30) == 10000


def test_tool_payload_masks_credentials_before_serialization_and_truncation():
    service = monitoring.MonitoringService(SimpleNamespace())
    payload = {'nested': [{'Authorization': 'tool-sensitive', 'tag': 'public'}]}
    stored = json.loads(service._serialize_tool_payload(payload))
    assert stored == {'nested': [{'Authorization': '***', 'tag': 'public'}]}
    assert payload['nested'][0]['Authorization'] == 'tool-sensitive'
    assert service._serialize_tool_payload({'token': 'tool-sensitive'}, 10) == '{"token": ... [truncated 6 chars]'
    # This key cannot be encoded by json.dumps even with default=str.
    assert service._serialize_tool_payload({('invalid',): payload}) == '[unserializable tool payload]'


async def test_diff_detail_and_resource_identity_before_enqueue(monkeypatch):
    service = trace.WorkspaceSettingsService(SimpleNamespace())
    enqueue = Mock(return_value=True)
    monkeypatch.setattr(service, '_enqueue', enqueue)
    service.effective_level = AsyncMock(return_value=2)
    before = {'config': {'headers': [{'X-Api-Key': 'old-sensitive', 'mode': 'one'}]}}
    after = {'config': {'headers': [{'Cookie': 'new-sensitive', 'mode': 'two'}]}, 'label': 'x' * 321}
    deep = {'a': {'b': {'c': {'d': [{'password': 'deep-sensitive'}]}}}}
    changes = trace.changed_fields(before, after)
    assert await service.record_request(
        None, workspace_uuid='a', method='PUT', route='/bots', changes=changes, detail=deep
    )
    row = enqueue.call_args.args[0]
    diff, label = json.loads(row['changes'])
    assert json.loads(diff['before'])['headers'] == [{'X-Api-Key': trace.REDACTED_SENTINEL, 'mode': 'one'}]
    assert json.loads(diff['after'])['headers'] == [{'Cookie': trace.REDACTED_SENTINEL, 'mode': 'two'}]
    assert label['after'] == 'x' * 319 + '…'
    assert not any(secret in json.dumps(row) for secret in ('old-sensitive', 'new-sensitive', 'deep-sensitive'))
    assert json.loads(row['detail'])['a']['b']['c']['d'] == [trace.REDACTED_SENTINEL]
    assert trace.resolve_resource_identity({}, {'name': {'password': 'identity-sensitive'}, 'uuid': 'safe'}) == 'safe'
    assert trace.resolve_resource_identity({'name': 'valid'}, {}) == 'valid'


async def test_request_workspace_conflict_is_rejected_before_policy_lookup():
    service = trace.WorkspaceSettingsService(SimpleNamespace())
    service.effective_level = AsyncMock(return_value=2)
    ctx = SimpleNamespace(workspace_uuid='a', workspace=SimpleNamespace(role='owner'))
    assert not await service.record_request(ctx, workspace_uuid='b', method='POST', route='/bots')
    service.effective_level.assert_not_awaited()


async def test_retention_cannot_enter_a_different_active_scope():
    app = SimpleNamespace(logger=logging.getLogger(__name__))
    app.persistence_mgr = PersistenceManager(app)
    service = trace.WorkspaceSettingsService(app)
    async with app.persistence_mgr.tenant_scope('a'):
        with pytest.raises(CrossScopeTransactionError):
            await service.prune('b', retention_days=1, max_rows=100)


def _seed_history(db):
    tails = {}
    for rid, (workspace, action) in enumerate(
        [('a', 'update'), ('b', 'update'), ('a', 'view'), ('b', 'view'), ('a', 'update')], start=1
    ):
        fields = dict(
            id=rid,
            workspace_uuid=workspace,
            action=action,
            level=1,
            outcome='ok',
            prev_hash=tails.get(workspace),
            created_at=STAMP,
        )
        tails[workspace] = trace.compute_record_hash(fields)
        db.execute(sa.insert(Log).values(**fields, record_hash=tails[workspace]))


async def test_filtered_export_checks_immediate_workspace_predecessor(database):
    app, db = database
    _seed_history(db)
    service = trace.WorkspaceSettingsService(app)
    result = await service.export_logs('a', action='update', max_rows=10**30)
    assert result['limit'] == trace.MAX_EXPORT_ROWS
    assert [row['id'] for row in result['records']] == [5, 1]
    assert result['tampered_count'] == 0
    db.execute(sa.update(Log).where(Log.id == 3).values(record_hash='changed'))
    narrowed = await service.export_logs('a', action='update', max_rows=-1)
    assert [row['id'] for row in narrowed['records']] == [5]
    assert narrowed['tampered_count'] == 1
    assert narrowed['records'][0]['integrity_ok'] and not narrowed['records'][0]['chain_ok']


async def test_trace_paging_and_exact_scan_boundary(database, monkeypatch):
    app, db = database
    _seed_history(db)
    service = trace.WorkspaceSettingsService(app)
    monkeypatch.setattr(trace, 'MAX_INTEGRITY_SCAN_ROWS', 2)
    page = await service.query_logs('a', limit=1, offset=1)
    assert [row['id'] for row in page['records']] == [3]
    assert (page['total'], page['scanned_count'], page['scan_truncated']) == (3, 2, True)
    exact = await service.query_logs('b', limit=10**30, offset=-8)
    assert (exact['limit'], exact['offset']) == (trace.MAX_PAGE_SIZE, 0)
    assert (exact['total'], exact['scanned_count'], exact['scan_truncated']) == (2, 2, False)
    far = await service.query_logs('a', limit=-5, offset=10**30)
    assert (far['records'], far['total'], far['limit'], far['offset']) == ([], 3, 1, 10**30)


async def test_integrity_cache_bounds_distinct_searches(database, monkeypatch):
    app, db = database
    _seed_history(db)
    service = trace.WorkspaceSettingsService(app)
    monkeypatch.setattr(trace, '_MAX_INTEGRITY_CACHE_VIEWS', 2)
    for term, count in [('update', 2), ('view', 1), ('missing', 0), ('update', 2)]:
        result = await service.query_logs('a', search=term)
        assert result['scanned_count'] == result['total'] == count
        assert len(service._integrity_cache) <= 2


async def test_trim_uses_bounded_bind_count_and_reports_actual_deletions(database):
    app, db = database
    _seed_history(db)
    for rid in range(6, 40):
        db.execute(sa.insert(Log).values(id=rid, workspace_uuid='a', created_at=STAMP))
    db.connection.driver_connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)
    service = trace.WorkspaceSettingsService(app)
    assert await service._delete_oldest('a', 35) == 35
    assert db.execute(sa.select(Log.id).order_by(Log.id)).scalars().all() == [2, 4, 38, 39]
    assert await service._delete_oldest('a', 35) == 2
    assert await service.count_logs('b') == 2


async def test_provider_update_audit_omits_unchanged_fields_and_redacts_url_credentials(monkeypatch):
    service = trace.WorkspaceSettingsService(SimpleNamespace())
    queued = []
    monkeypatch.setattr(service, '_enqueue', lambda record: queued.append(record) or True)
    service.effective_level = AsyncMock(return_value=2)

    secret_url = 'https://alice:super-secret-pass@api.example.com/v1?api_key=sk-live-999&mode=fast'
    previous = {
        'uuid': 'prov-1',
        'name': 'Old Provider',
        'base_url': secret_url,
        'api_keys': ['sk-live-999'],
    }
    # Partial update changing only name must not diff omitted base_url.
    submitted_name_only = {'name': 'New Provider'}
    previous_subset = {k: previous.get(k) for k in submitted_name_only}
    changes_name_only = trace.changed_fields(previous_subset, submitted_name_only)
    assert changes_name_only == [{'field': 'name', 'before': 'Old Provider', 'after': 'New Provider'}]

    # Updating base_url must redact URL credentials before truncation/serialization.
    new_secret_url = 'https://bob:next-secret@api.example.com/v2?token=tok-abc-123'
    changes_url = trace.changed_fields(
        {'base_url': secret_url},
        {'base_url': new_secret_url},
    )
    assert await service.record_request(
        None,
        workspace_uuid='ws-a',
        method='PUT',
        route='/api/v1/provider/providers/prov-1',
        changes=changes_url,
        detail={'base_url': new_secret_url, 'nested': {'endpoint_url': secret_url}},
    )
    assert len(queued) == 1
    serialized = json.dumps(queued[0], ensure_ascii=False)
    for leaked in ('super-secret-pass', 'sk-live-999', 'next-secret', 'tok-abc-123'):
        assert leaked not in serialized
    assert json.loads(queued[0]['changes']) == [
        {
            'field': 'base_url',
            'before': 'https://***@api.example.com/v1?api_key=***&mode=fast',
            'after': 'https://***@api.example.com/v2?token=***',
        }
    ]


def test_url_named_container_fields_recursively_redact_nested_secrets():
    old_obj = {
        'url': 'https://alice:old-pass@api.example.com/v1?token=old-tok',
        'password': 'old-nested-password',
        'token': 'old-nested-token',
    }
    new_obj = {
        'url': 'https://bob:new-pass@api.example.com/v2?api_key=new-key',
        'password': 'new-nested-password',
        'token': 'new-nested-token',
    }

    redacted = trace.redact_payload(
        {
            'proxy_url': new_obj,
            'endpoint_url': ['https://carol:list-pass@api.example.com/v3?token=list-tok', new_obj],
        }
    )
    changes = trace.changed_fields({'proxy_url': old_obj}, {'proxy_url': new_obj})
    serialized = json.dumps({'redacted': redacted, 'changes': changes}, ensure_ascii=False)
    for leaked in (
        'old-pass',
        'old-tok',
        'old-nested-password',
        'old-nested-token',
        'new-pass',
        'new-key',
        'new-nested-password',
        'new-nested-token',
        'list-pass',
        'list-tok',
    ):
        assert leaked not in serialized
    assert redacted['proxy_url'] == {
        'url': 'https://***@api.example.com/v2?api_key=***',
        'password': trace.REDACTED_SENTINEL,
        'token': trace.REDACTED_SENTINEL,
    }
    assert redacted['endpoint_url'][0] == 'https://***@api.example.com/v3?token=***'
    assert redacted['endpoint_url'][1] == redacted['proxy_url']
