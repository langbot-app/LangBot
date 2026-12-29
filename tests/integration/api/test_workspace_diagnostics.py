"""Read persisted monitoring and operation records through the workspace HTTP API."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import csv
import io

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.controller.groups.monitoring import MonitoringRouterGroup
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.operation_trace.routes import SettingsRouterGroup
from langbot.pkg.operation_trace.service import (
    ACTION_RULES_BY_ACTION,
    OPERATION_LEVEL_MUTATION,
    WorkspaceSettingsService,
)
from tests.integration.api.test_workspaces import (
    _auth,
    new_workspace_api as new_workspace_api,
    workspace_api as workspace_api,
)


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _data(response):
    assert response.status_code == 200
    payload = await response.get_json()
    assert payload['code'] == 0
    return payload['data']


async def _csv(response):
    assert response.status_code == 200
    assert response.mimetype == 'text/csv'
    assert response.headers['Content-Disposition'].startswith('attachment;')
    body = await response.get_data()
    assert body.startswith(b'\xef\xbb\xbf')
    return list(csv.DictReader(io.StringIO(body.decode('utf-8-sig'))))


@pytest.fixture
async def monitoring_api(workspace_api):  # noqa: F811
    application, client, _, token = workspace_api
    binding = await application.workspace_service.get_local_execution_binding()
    service = application.monitoring_service = MonitoringService(application)
    await MonitoringRouterGroup(application, client.app).initialize()
    # Give both bots real persisted records. The negative control must disappear
    # from filtered lists, message details and exports alike.
    ids = {}
    for bot in ('orders', 'returns'):
        context = ExecutionContext(
            instance_uuid=binding.instance_uuid,
            workspace_uuid=binding.workspace_uuid,
            placement_generation=binding.placement_generation,
            bot_uuid=bot,
            pipeline_uuid='desk',
        )
        source = dict(bot_id=bot, bot_name=bot, pipeline_id='desk', pipeline_name='Desk', session_id=bot)
        message = await service.record_message(context, **source, message_content=f'{bot}, "parcel"')
        await service.record_llm_call(
            context, **source, model_name='local', input_tokens=7, output_tokens=4, duration=12, message_id=message
        )
        await service.record_tool_call(
            context, tool_name='lookup', tool_source='native', duration=4, message_id=message
        )
        await service.record_embedding_call(
            context,
            model_name='index',
            prompt_tokens=3,
            total_tokens=3,
            duration=2,
            input_count=1,
            knowledge_base_id=bot,
            message_id=message,
        )
        await service.record_error(
            context, **source, error_type='DeliveryError', error_message=f'{bot} closed', message_id=message
        )
        ids[bot] = message
    return client, _auth(token, binding.workspace_uuid), ids


async def test_message_details_and_overview_agree_with_the_selected_bot(monitoring_api):
    client, headers, ids = monitoring_api
    both = await _data(await client.get('/api/v1/monitoring/overview', headers=headers))
    assert (both['total_messages'], both['model_calls']) == (2, 4)
    selected = await _data(await client.get('/api/v1/monitoring/overview?botId=orders', headers=headers))
    assert (selected['total_messages'], selected['llm_calls']) == (1, 1)
    message = ids['orders']
    detail = await _data(await client.get(f'/api/v1/monitoring/messages/{message}/details', headers=headers))
    assert detail['message']['message_content'] == 'orders, "parcel"'
    assert detail['llm_stats']['total_tokens'] == 11
    assert [row['message_id'] for row in detail['llm_calls']] == [message]
    assert [row['error_message'] for row in detail['errors']] == ['orders closed']


async def test_filtered_monitoring_lists_and_csv_keep_the_same_message(monitoring_api):
    client, headers, ids = monitoring_api
    for route, field, query in (
        ('llm-calls', 'llm_calls', 'botId'),
        ('tool-calls', 'tool_calls', 'botId'),
        ('errors', 'errors', 'botId'),
        ('embedding-calls', 'embedding_calls', 'knowledgeBaseId'),
    ):
        page = await _data(await client.get(f'/api/v1/monitoring/{route}?{query}=returns', headers=headers))
        assert page['total'] == 1, route
        assert [row['message_id'] for row in page[field]] == [ids['returns']], route

    rows = await _csv(await client.get('/api/v1/monitoring/export?type=messages&botId=returns', headers=headers))
    assert [(row['id'], row['message_content']) for row in rows] == [(ids['returns'], 'returns, "parcel"')]


async def test_operation_export_respects_action_filter_and_preserves_csv_fields(workspace_api):  # noqa: F811
    application, client, _, token = workspace_api
    binding = await application.workspace_service.get_local_execution_binding()
    service = application.workspace_settings_service = WorkspaceSettingsService(application)
    await SettingsRouterGroup(application, client.app).initialize()
    headers = _auth(token, binding.workspace_uuid)
    try:
        for action in ('settings_update', 'member_invite'):
            assert await service.record(
                binding.workspace_uuid,
                rule=ACTION_RULES_BY_ACTION[action],
                level=OPERATION_LEVEL_MUTATION,
                summary=f'{action}, "desk"',
            )
        await service.flush_pending()
        rows = await _csv(
            await client.get('/api/v1/settings/operation-logs/export?action=settings_update', headers=headers)
        )
        assert [(row['action'], row['summary']) for row in rows] == [('settings_update', 'settings_update, "desk"')]
        other = await _csv(
            await client.get('/api/v1/settings/operation-logs/export?action=member_invite', headers=headers)
        )
        assert [row['action'] for row in other] == ['member_invite']
    finally:
        if service._writer_task is not None:
            service._writer_task.cancel()
            with suppress(asyncio.CancelledError):
                await service._writer_task
