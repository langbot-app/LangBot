"""Deterministic hardening checks for WebSocket chat and HTTP-Bot ingress."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import quart

from langbot.pkg.api.http.controller.groups.pipelines import websocket_chat as websocket_chat_module
from langbot.pkg.platform.sources.http_bot import HttpBotAdapter
from langbot.pkg.platform.sources.websocket_adapter import WebSocketAdapter


@pytest.mark.parametrize(
    ('raw_message', 'expected'),
    [
        ('{"type":"ping"}', {'type': 'ping'}),
        (b'{"type":"ping"}', {'type': 'ping'}),
    ],
)
def test_websocket_decoder_accepts_bounded_json_objects(raw_message, expected):
    assert websocket_chat_module.decode_websocket_message(raw_message) == expected


@pytest.mark.parametrize(
    ('raw_message', 'error'),
    [
        ('[]', 'JSON object'),
        (b'\xff', 'Invalid JSON'),
        ('x' * (getattr(websocket_chat_module, '_MAX_WEBSOCKET_FRAME_BYTES', 1024 * 1024) + 1), 'exceeds 1 MiB'),
    ],
)
def test_websocket_decoder_rejects_non_objects_bad_binary_and_oversized_frames(raw_message, error):
    with pytest.raises(ValueError, match=error):
        websocket_chat_module.decode_websocket_message(raw_message)


def test_websocket_decoder_rejects_deeply_nested_json_without_recursion_failure():
    with pytest.raises(ValueError, match='Invalid JSON format'):
        websocket_chat_module.decode_websocket_message('[' * 10_000 + ']' * 10_000)


@pytest.mark.asyncio
async def test_dashboard_receive_reports_invalid_frame_and_keeps_connection_loop_alive(monkeypatch):
    class FakeWebSocket:
        def __init__(self):
            self.frames = iter([b'[]', '{"type":"ping"}', '{"type":"disconnect"}'])

        async def receive(self):
            return next(self.frames)

    fake_websocket = FakeWebSocket()
    monkeypatch.setattr(websocket_chat_module.quart, 'websocket', fake_websocket)
    monkeypatch.setattr(
        websocket_chat_module,
        'ws_connection_manager',
        SimpleNamespace(update_activity=AsyncMock()),
    )
    connection = SimpleNamespace(
        connection_id='connection-a',
        is_active=True,
        send_queue=asyncio.Queue(),
    )
    router = object.__new__(websocket_chat_module.WebSocketChatRouterGroup)

    await router._handle_receive(connection, Mock(), Mock(), 'token')

    assert await connection.send_queue.get() == {
        'type': 'error',
        'message': 'WebSocket message must be a JSON object',
    }
    assert (await connection.send_queue.get())['type'] == 'pong'
    assert await connection.send_queue.get() is None
    assert connection.is_active is False


@pytest.mark.asyncio
async def test_websocket_adapter_rejects_malformed_message_chain_before_processing():
    adapter = WebSocketAdapter.model_construct(ap=Mock(), logger=Mock())
    connection = SimpleNamespace(
        pipeline_uuid='pipeline-a',
        session_type='person',
        session_id=None,
    )

    with pytest.raises(ValueError, match='message must be a list of objects'):
        await adapter.handle_websocket_message(connection, {'message': 'not-a-list'})


@pytest.mark.asyncio
async def test_http_bot_parse_error_does_not_echo_payload_details():
    logger = AsyncMock()
    adapter = HttpBotAdapter.model_construct(
        config={'signature_required': False},
        logger=logger,
        listeners={},
        idempotency_cache={},
        sync_waiters={},
        inbound_tasks=set(),
    )

    class Request:
        headers = {}

        async def get_data(self):
            return json.dumps(
                {
                    'session_id': 'session-a',
                    'message': 'secret-payload-not-a-list',
                }
            ).encode()

    app = quart.Quart(__name__)
    async with app.app_context():
        response, status = await adapter._handle_inbound(Request(), sync=False)
        body = await response.get_data(as_text=True)

    assert status == 400
    assert 'message is invalid' in body
    assert 'secret-payload' not in body


def test_http_bot_rejects_unsupported_session_type_instead_of_coercing_to_person():
    adapter = HttpBotAdapter.model_construct(
        config={'default_session_type': 'person'},
        logger=AsyncMock(),
    )

    with pytest.raises(ValueError, match='session_type must be person or group'):
        adapter._build_event(
            {
                'session_id': 'session-a',
                'session_type': 'service-account',
                'message': [{'type': 'Plain', 'text': 'hello'}],
            }
        )


@pytest.mark.parametrize('session_id', [None, ''])
def test_http_bot_rejects_empty_session_ids(session_id):
    adapter = HttpBotAdapter.model_construct(
        config={'default_session_type': 'person'},
        logger=AsyncMock(),
    )

    with pytest.raises(ValueError, match='session_id must not be empty'):
        adapter._build_event(
            {
                'session_id': session_id,
                'message': [{'type': 'Plain', 'text': 'hello'}],
            }
        )


@pytest.mark.asyncio
async def test_http_bot_reset_rejects_unsupported_session_type():
    adapter = HttpBotAdapter.model_construct(
        config={'default_session_type': 'person', 'signature_required': False},
        logger=AsyncMock(),
    )

    class Request:
        headers = {}

        async def get_data(self):
            return b'{"session_id":"session-a","session_type":"service-account"}'

    app = quart.Quart(__name__)
    async with app.app_context():
        response, status = await adapter._handle_reset(Request())
        body = await response.get_data(as_text=True)

    assert status == 400
    assert 'session_type must be person or group' in body


@pytest.mark.asyncio
async def test_http_bot_callback_failure_log_omits_url_and_secret(monkeypatch):
    logger = AsyncMock()
    adapter = HttpBotAdapter.model_construct(
        config={
            'callback_url': 'https://example.invalid/callback?token=secret-token',
            'callback_max_retries': 0,
            'callback_timeout': 1,
        },
        logger=logger,
    )

    class Response:
        status = 500

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class Session:
        def post(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr('langbot.pkg.platform.sources.http_bot.httpclient.get_session', lambda: Session())

    await adapter._deliver_callback({'session_id': 'private-session'})

    logged = ' '.join(str(call) for call in logger.warning.await_args_list)
    assert 'secret-token' not in logged
    assert 'example.invalid' not in logged
    assert 'private-session' not in logged
