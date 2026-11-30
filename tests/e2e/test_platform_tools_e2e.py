"""Real LocalAgent E2E coverage for Host platform tools."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from tests.e2e import test_local_runner_fake_provider as base


pytest_plugins = ('tests.e2e.test_local_runner_fake_provider',)


pytestmark = [pytest.mark.e2e, pytest.mark.local_agent]


PLATFORM_BOT_UUID = 'e2e-platform-bot'


class _RecordingPlatformAdapter:
    """Small adapter double at the real Host adapter boundary."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def get_supported_apis(self) -> list[str]:
        return ['send_message']

    async def send_message(self, target_type: str, target_id: str, message: Any) -> dict[str, str]:
        text = ''.join(getattr(part, 'text', '') for part in message.root)
        self.calls.append({'target_type': target_type, 'target_id': target_id, 'text': text})
        return {'message_id': 'e2e-platform-message'}


def _platform_event(event_id: str, conversation_id: str):
    event = base._event(
        event_id=event_id,
        conversation_id=conversation_id,
        text='Use the authorized platform tool.',
    )
    delivery = event.delivery.model_copy(
        update={
            'reply_target': {
                'target_type': 'private',
                'target_id': 'user-001',
                'message_id': 'message-001',
            },
            'platform_capabilities': {'supported_apis': ['send_message']},
        }
    )
    return event.model_copy(update={'bot_id': PLATFORM_BOT_UUID, 'source': 'platform', 'delivery': delivery})


def _tool_call(tool_name: str, arguments: dict[str, Any], call_id: str):
    from langbot_plugin.api.entities.builtin.provider import message as provider_message

    return provider_message.Message(
        role='assistant',
        content='',
        tool_calls=[
            provider_message.ToolCall(
                id=call_id,
                type='function',
                function=provider_message.FunctionCall(
                    name=tool_name,
                    arguments=json.dumps(arguments, ensure_ascii=False),
                ),
            )
        ],
    )


def _install_recording_bot(ap: Any) -> tuple[_RecordingPlatformAdapter, Any]:
    adapter = _RecordingPlatformAdapter()
    runtime_bot = SimpleNamespace(
        adapter=adapter,
        bot_entity=SimpleNamespace(uuid=PLATFORM_BOT_UUID, name='E2E Platform Bot'),
        enable=True,
    )
    original_get_bot = ap.platform_mgr.get_bot_by_uuid

    async def get_bot(context: Any, bot_uuid: str):
        if bot_uuid == PLATFORM_BOT_UUID:
            return runtime_bot
        return await original_get_bot(context, bot_uuid)

    ap.platform_mgr.get_bot_by_uuid = get_bot
    return adapter, original_get_bot


def _restore_recording_bot(ap: Any, original_get_bot: Any) -> None:
    ap.platform_mgr.get_bot_by_uuid = original_get_bot


@pytest.mark.contract('agent_platform_tools')
def test_platform_tool_catalog_uses_real_tool_manager_and_filters_grants(
    local_agent_e2e_tmpdir,
    local_agent_e2e_config_path,
    local_agent_runtime_process,
):
    """Only the explicitly granted platform tool reaches the real LocalAgent model call."""
    del local_agent_e2e_config_path, local_agent_runtime_process

    async def probe(ap):
        fake = await base._inject_llm_model(ap)
        assert ap.tool_mgr.__class__.__name__ == 'ToolManager'
        fake.queue_llm_responses('catalog complete')
        binding = base._binding(binding_id='e2e-platform-catalog-binding')
        binding.resource_policy.allowed_platform_tool_names = ['event_reply']
        messages = await base._run_runner(
            ap,
            _platform_event('e2e-platform-catalog-event', 'e2e-platform-catalog-conversation'),
            binding,
        )
        funcs = fake._invoke_payloads[0]['funcs']
        return messages, [(tool.name, tool.parameters) for tool in funcs]

    messages, tools = base._run_local_agent_probe(local_agent_e2e_tmpdir, probe)

    assert [message.content for message in messages] == ['catalog complete']
    names = {name for name, _ in tools}
    assert 'event_reply' in names
    assert 'platform_send_message' not in names
    event_reply_schema = dict(tools)['event_reply']
    assert event_reply_schema['required'] == ['text']
    assert event_reply_schema['properties']['text']['type'] == 'string'


@pytest.mark.contract('agent_platform_tools')
def test_platform_tool_call_crosses_runtime_and_records_side_effect(
    local_agent_e2e_tmpdir,
    local_agent_e2e_config_path,
    local_agent_runtime_process,
):
    """A real LocalAgent tool call reaches the Host handler and the adapter."""
    del local_agent_e2e_config_path, local_agent_runtime_process
    event_id = 'e2e-platform-call-event'

    async def probe(ap):
        fake = await base._inject_llm_model(ap)
        adapter, original_get_bot = _install_recording_bot(ap)
        try:
            fake.queue_llm_responses(
                _tool_call('event_reply', {'text': 'platform side effect'}, 'platform-reply-call'),
                'final after platform tool',
            )
            binding = base._binding(binding_id='e2e-platform-call-binding')
            binding.resource_policy.allowed_platform_tool_names = ['event_reply']
            messages = await base._run_runner(
                ap,
                _platform_event(event_id, 'e2e-platform-call-conversation'),
                binding,
            )
            return (
                messages,
                adapter.calls,
                [[base._message_text(message) for message in payload['messages']] for payload in fake._invoke_payloads],
            )
        finally:
            _restore_recording_bot(ap, original_get_bot)

    messages, adapter_calls, payload_texts = base._run_local_agent_probe(local_agent_e2e_tmpdir, probe)

    assert [base._message_text(message) for message in messages] == ['final after platform tool']
    assert adapter_calls == [{'target_type': 'private', 'target_id': 'user-001', 'text': 'platform side effect'}]
    assert any('e2e-platform-message' in text for text in payload_texts[-1])

    with sqlite3.connect(local_agent_e2e_tmpdir / 'data' / 'langbot.db') as connection:
        run_id, status = connection.execute(
            'SELECT run_id, status FROM agent_run WHERE event_id = ?',
            (event_id,),
        ).fetchone()
        assert status == 'completed'
        rows = connection.execute(
            'SELECT type, data_json FROM agent_run_event WHERE run_id = ? ORDER BY sequence',
            (run_id,),
        ).fetchall()

    assert [row[0] for row in rows] == [
        'tool.call.started',
        'tool.call.completed',
        'message.completed',
        'run.completed',
    ]
    assert 'e2e-platform-message' in rows[1][1]


@pytest.mark.contract('agent_platform_tools')
def test_unauthorized_platform_tool_call_is_rejected_without_adapter_side_effect(
    local_agent_e2e_tmpdir,
    local_agent_e2e_config_path,
    local_agent_runtime_process,
):
    """A model-issued call for an ungranted platform tool is rejected by the Runner boundary."""
    del local_agent_e2e_config_path, local_agent_runtime_process
    event_id = 'e2e-platform-unauthorized-event'

    async def probe(ap):
        fake = await base._inject_llm_model(ap)
        adapter, original_get_bot = _install_recording_bot(ap)
        try:
            fake.queue_llm_responses(
                _tool_call(
                    'platform_send_message',
                    {'target_type': 'private', 'target_id': 'user-001', 'text': 'must be rejected'},
                    'unauthorized-platform-call',
                ),
                'unauthorized call rejected',
            )
            binding = base._binding(binding_id='e2e-platform-unauthorized-binding')
            binding.resource_policy.allowed_platform_tool_names = ['event_reply']
            messages = await base._run_runner(
                ap,
                _platform_event(event_id, 'e2e-platform-unauthorized-conversation'),
                binding,
            )
            return messages, adapter.calls, fake._invoke_payloads
        finally:
            _restore_recording_bot(ap, original_get_bot)

    messages, adapter_calls, payloads = base._run_local_agent_probe(local_agent_e2e_tmpdir, probe)

    assert [base._message_text(message) for message in messages] == ['unauthorized call rejected']
    assert adapter_calls == []
    assert all(tool.name != 'platform_send_message' for tool in payloads[0]['funcs'])
    unauthorized_result = base._message_text(payloads[1]['messages'][-1])
    assert 'not authorized' in unauthorized_result

    with sqlite3.connect(local_agent_e2e_tmpdir / 'data' / 'langbot.db') as connection:
        run_id, status = connection.execute(
            'SELECT run_id, status FROM agent_run WHERE event_id = ?',
            (event_id,),
        ).fetchone()
        assert status == 'completed'
        rows = connection.execute(
            'SELECT type, data_json FROM agent_run_event WHERE run_id = ? ORDER BY sequence',
            (run_id,),
        ).fetchall()

    assert [row[0] for row in rows] == [
        'tool.call.started',
        'tool.call.completed',
        'message.completed',
        'run.completed',
    ]
    assert 'not authorized' in rows[1][1]
