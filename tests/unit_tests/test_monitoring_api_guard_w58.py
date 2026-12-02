"""Focused W58 guards for monitoring helpers and HTTP boundary decisions."""

from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest
from werkzeug.exceptions import BadRequest

from langbot.pkg.api.http.controller import group
from langbot.pkg.api.http.controller.groups.monitoring import (
    parse_iso_datetime,
    validate_monitoring_window,
)
from langbot.pkg.api.http.service import monitoring
from langbot.pkg.pipeline import plugin_diagnostics


def test_parse_iso_datetime_normalizes_z_and_offsets_to_naive_utc():
    assert parse_iso_datetime(None) is None
    assert parse_iso_datetime('') is None
    assert parse_iso_datetime('2026-01-02T03:04:05') == datetime.datetime(2026, 1, 2, 3, 4, 5)
    assert parse_iso_datetime('2026-01-02T03:04:05Z') == datetime.datetime(2026, 1, 2, 3, 4, 5)
    assert parse_iso_datetime('2026-01-02T11:04:05+08:00') == datetime.datetime(2026, 1, 2, 3, 4, 5)


def test_parse_iso_datetime_rejects_malformed_timestamps_with_bad_request():
    for invalid in ('not-an-iso-timestamp', '2026-99-99T00:00:00Z', '12345'):
        with pytest.raises(BadRequest):
            parse_iso_datetime(invalid)


def test_validate_monitoring_window_enforces_positive_one_year_window():
    start = datetime.datetime(2026, 1, 1)
    validate_monitoring_window(start, start + datetime.timedelta(days=365))
    validate_monitoring_window(start, start, allow_point_window=True)

    for end in (start, start - datetime.timedelta(seconds=1), start + datetime.timedelta(days=366)):
        with pytest.raises(BadRequest):
            validate_monitoring_window(start, end)


def test_monitoring_metric_helpers_preserve_status_time_percentile_and_preview_contracts():
    assert monitoring._status_group('timeout', 'agent') == 'failed'
    assert monitoring._status_group('pending', 'pipeline') == 'running'
    assert monitoring._status_group('fixture-status', 'agent') == 'fixture-status'

    aware = datetime.datetime(1970, 1, 1, 8, 0, 1, 500000, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
    assert monitoring._epoch_ms(None) is None
    assert monitoring._epoch_ms(aware) == 1500
    assert monitoring._epoch_ms(datetime.datetime(1970, 1, 1, 0, 0, 1, 500000)) == 1500

    assert monitoring._percentile_ms([], 0.5) is None
    assert monitoring._percentile_ms([10, 20, 30, 40], 0) == 10
    assert monitoring._percentile_ms([10, 20, 30, 40], 0.5) == 20
    assert monitoring._percentile_ms([10, 20, 30, 40], 1) == 40

    nested = '{"content": [{"text": "hello"}, {"items": [{"text": "world"}]}]}'
    assert monitoring._message_preview(nested) == 'hello world'
    assert monitoring._message_preview('fixture-' * 30, limit=12) == 'fixture-fixt'
    assert monitoring._message_preview('{not-json', limit=4) == '{not'


def test_router_group_status_and_auth_helpers_keep_failure_boundaries():
    assert group.RouterGroup._extract_status_code(('body', 418), None) == 418
    assert group.RouterGroup._extract_status_code(SimpleNamespace(status_code=207), None) == 207
    assert group.RouterGroup._extract_status_code(None, SimpleNamespace(status_code=503)) == 503
    assert group.RouterGroup._extract_status_code(None, ValueError('fixture')) == 500
    assert group.RouterGroup._extract_status_code(None, None) == 200

    assert group.RouterGroup._is_transient_auth_failure(OSError('fixture')) is True
    assert group.RouterGroup._is_transient_auth_failure(PermissionError('fixture')) is False
    assert group.RouterGroup._is_transient_auth_failure(ValueError('fixture')) is False


def test_router_group_injects_only_parameters_declared_by_handler():
    async def handler(user_email, account, request_context):
        return user_email, account, request_context

    context = object()
    account = object()
    kwargs = {}
    group.RouterGroup._inject_handler_context(handler, kwargs, 'test-user@example.com', context, account)
    assert kwargs == {
        'user_email': 'test-user@example.com',
        'account': account,
        'request_context': context,
    }

    async def ctx_handler(ctx):
        return ctx

    kwargs = {}
    group.RouterGroup._inject_handler_context(ctx_handler, kwargs, None, context)
    assert kwargs == {'ctx': context}


def test_plugin_diagnostic_payload_keeps_exact_query_and_delivery_evidence():
    query = SimpleNamespace(
        query_id='query-fixture',
        message_event=SimpleNamespace(),
        current_stage_name='',
    )
    payload = plugin_diagnostics._build_delivery_failure_payload(
        plugin_ref={'author': 'test-user', 'name': 'fixture-plugin'},
        event_name=None,
        is_approximate=True,
        query=query,
        response_index=2,
        message_chain=['fixture-component'],
        error=ValueError('fixture failure'),
    )

    assert payload['level'] == 'ERROR'
    assert payload['code'] == 'response_delivery_failed'
    assert payload['plugin'] == {'author': 'test-user', 'name': 'fixture-plugin'}
    assert payload['query'] == {
        'query_id': 'query-fixture',
        'event_name': 'SimpleNamespace',
        'stage': 'SendResponseBackStage',
        'response_index': 2,
    }
    assert payload['details']['message_component_types'] == ['str']
    assert 'attribution_warning' in payload['details']
    assert payload['delivery']['error_type'] == 'ValueError'
    assert payload['delivery']['error_message'] == 'fixture failure'
