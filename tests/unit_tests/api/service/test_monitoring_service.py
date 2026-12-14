from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.platform.adapters.qwpad import QWPadAdapter


class _MonitoringMessageRow:
    """Match the Row shape returned by Core connections for ORM selects."""

    id = 'message-1'
    bot_id = 'bot-1'
    bot_name = 'QA Bot'
    pipeline_id = 'pipeline-1'
    pipeline_name = 'QA Pipeline'
    session_id = 'person_1'

    def __getitem__(self, index: int) -> str:
        assert index == 0
        return self.id


@pytest.mark.asyncio
async def test_session_contact_names_are_limited_to_unnamed_sessions_for_the_requested_bot():
    adapter = QWPadAdapter({'access_token': 'wxa_synthetic'}, AsyncMock(spec=AbstractEventLogger))
    adapter._client.contact_names = AsyncMock(return_value={'123': '测试昵称'})
    runtime = SimpleNamespace(adapter=adapter)
    platform_mgr = SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=runtime))
    service = MonitoringService(SimpleNamespace(platform_mgr=platform_mgr))
    context = ExecutionContext(instance_uuid='instance', workspace_uuid='workspace', placement_generation=1)
    rows = [
        {'bot_id': 'bot-a', 'platform': 'person', 'user_id': '123', 'user_name': '123'},
        {'bot_id': 'bot-a', 'platform': 'group', 'user_id': '456', 'user_name': 'Existing name'},
        {'bot_id': 'bot-b', 'platform': 'person', 'user_id': '789', 'user_name': None},
    ]
    assert await service.session_contact_names(context, 'bot-a', rows) == {'123': '测试昵称'}
    assert rows[0]['user_name'] == '123'
    adapter._client.contact_names.assert_awaited_once_with(['123'])
    platform_mgr.get_bot_by_uuid.assert_awaited_once_with(context, 'bot-a')


@pytest.mark.asyncio
async def test_record_tool_call_uses_full_monitoring_message_row_for_context():
    message_row = _MonitoringMessageRow()
    select_result = Mock(first=Mock(return_value=message_row))
    insert_result = Mock()
    persistence_mgr = SimpleNamespace(
        execute_async=AsyncMock(side_effect=[select_result, insert_result]),
    )
    service = MonitoringService(SimpleNamespace(persistence_mgr=persistence_mgr))

    await service.record_tool_call(
        ExecutionContext(
            instance_uuid='instance-test',
            workspace_uuid='workspace-test',
            placement_generation=1,
        ),
        tool_name='exec',
        tool_source='native',
        duration=12,
        message_id='message-1',
    )

    insert_statement = persistence_mgr.execute_async.await_args_list[1].args[0]
    values = insert_statement.compile().params
    assert values['workspace_uuid'] == 'workspace-test'
    assert values['bot_id'] == 'bot-1'
    assert values['pipeline_id'] == 'pipeline-1'
    assert values['session_id'] == 'person_1'
    assert values['message_id'] == 'message-1'
