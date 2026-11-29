from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import quart

from langbot.pkg.operation_trace.routes import SettingsRouterGroup


pytestmark = pytest.mark.asyncio


def _access(role: str) -> SimpleNamespace:
    return SimpleNamespace(
        workspace=SimpleNamespace(uuid='workspace-a'),
        membership=SimpleNamespace(uuid='membership-a', role=role, projection_revision=4),
        execution=SimpleNamespace(instance_uuid='instance-a', placement_generation=7),
    )


async def _client(role: str = 'owner'):
    account = SimpleNamespace(uuid='account-a', user='owner@example.com')
    service = SimpleNamespace(
        describe_governance=AsyncMock(
            return_value={
                'configured_level': 2,
                'retention_days': 30,
                'max_rows': 20000,
                'dedupe_window_seconds': 60,
            }
        ),
        set_operation_level=AsyncMock(
            return_value={
                'configured_level': 3,
                'retention_days': 90,
                'max_rows': 30000,
                'dedupe_window_seconds': 10,
            }
        ),
        effective_level=AsyncMock(return_value=3),
        record=AsyncMock(),
        query_logs=AsyncMock(return_value={'records': [], 'total': 0}),
        list_filter_options=AsyncMock(return_value={'actions': ['settings_view'], 'resource_types': []}),
        export_logs=AsyncMock(
            return_value={
                'exported_at': '2026-01-02T03:04:05',
                'records': [
                    {
                        'id': 11,
                        'created_at': '2026-01-02T03:04:05',
                        'action': 'settings_view',
                        'resource_type': 'workspace_settings',
                        'resource_id': None,
                        'actor_account_uuid': 'account-a',
                        'actor_name': '张三',
                        'actor_role': 'owner',
                        'principal_type': 'account',
                        'http_method': 'GET',
                        'route': '/api/v1/settings/governance',
                        'outcome': 'ok',
                        'status_code': 200,
                        'level_name': 'read',
                        'integrity_ok': True,
                        'chain_ok': True,
                        'tampered': False,
                        'record_hash': 'hash',
                        'prev_hash': None,
                        'duration_ms': 2,
                        'summary': 'viewed',
                        'changes': {'level': 'read'},
                        'detail': None,
                    }
                ],
            }
        ),
    )
    ap = SimpleNamespace(
        user_service=SimpleNamespace(
            get_authenticated_account=AsyncMock(return_value=account),
            get_user_by_uuid=AsyncMock(return_value=account),
        ),
        workspace_collaboration_service=SimpleNamespace(
            resolve_account_workspace=AsyncMock(return_value=_access(role))
        ),
        workspace_settings_service=service,
        operation_trace_active=False,
    )
    app = quart.Quart(__name__)
    router = SettingsRouterGroup(ap, app)
    await router.initialize()
    return app.test_client(), service


async def test_governance_read_and_write_routes_preserve_payload_and_role_gate():
    client, service = await _client()
    headers = {'Authorization': 'Bearer token'}

    response = await client.get('/api/v1/settings/governance', headers=headers)
    assert response.status_code == 200
    assert (await response.get_json())['data']['configured_level'] == 2

    response = await client.put(
        '/api/v1/settings/governance',
        headers=headers,
        json={'level': 3, 'retention_days': 90, 'max_rows': 30000, 'dedupe_window_seconds': 10},
    )
    assert response.status_code == 200
    service.set_operation_level.assert_awaited_once_with(
        'workspace-a', 3, retention_days=90, max_rows=30000, dedupe_window_seconds=10
    )
    service.record.assert_awaited_once()

    viewer_client, viewer_service = await _client('viewer')
    response = await viewer_client.put(
        '/api/v1/settings/governance',
        headers=headers,
        json={'level': 3},
    )
    assert response.status_code == 403
    assert (await response.get_json())['code'] == 'permission_denied'
    viewer_service.set_operation_level.assert_not_awaited()


async def test_operation_log_query_filters_timestamps_and_invalid_integer():
    client, service = await _client()
    response = await client.get(
        '/api/v1/settings/operation-logs'
        '?limit=bad&offset=4&action=member_invite&resource_type=member'
        '&actor=account-b&level=bad&since=2026-01-02T01:02:03Z&until=not-a-date&integrity=issues',
        headers={'Authorization': 'Bearer token'},
    )
    assert response.status_code == 200
    service.query_logs.assert_awaited_once()
    args = service.query_logs.await_args.args
    kwargs = service.query_logs.await_args.kwargs
    assert args == ('workspace-a',)
    assert kwargs == {
        'limit': 50,
        'offset': 4,
        'action': 'member_invite',
        'resource_type': 'member',
        'actor_account_uuid': 'account-b',
        'level': 0,
        'since': __import__('datetime').datetime(2026, 1, 2, 1, 2, 3),
        'until': None,
        'integrity': 'issues',
    }


async def test_filter_route_adds_governance_and_export_is_csv():
    client, service = await _client()
    response = await client.get('/api/v1/settings/operation-logs/filters', headers={'Authorization': 'Bearer token'})
    assert response.status_code == 200
    assert (await response.get_json())['data']['governance']['configured_level'] == 2
    service.list_filter_options.assert_awaited_once_with('workspace-a')

    response = await client.get(
        '/api/v1/settings/operation-logs/export?level=3&since=2026-01-02T00:00:00Z',
        headers={'Authorization': 'Bearer token'},
    )
    assert response.status_code == 200
    assert response.content_type == 'text/csv; charset=utf-8'
    assert response.headers['Content-Disposition'] == ('attachment; filename="operation-logs-2026-01-02T030405.csv"')
    assert (await response.get_data()).startswith(b'\xef\xbb\xbf')
    body = await response.get_data(as_text=True)
    assert '"张三"' in body
    assert '"{""level"": ""read""}"' in body
    service.export_logs.assert_awaited_once()
