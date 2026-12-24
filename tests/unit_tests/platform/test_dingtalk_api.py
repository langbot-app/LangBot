"""Tests for DingTalk A2UI API payloads."""

import base64
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from langbot.libs.dingtalk_api.a2ui import create_text_card_messages, update_text_card_messages
from langbot.libs.dingtalk_api.api import DingTalkClient
from langbot.pkg.i18n import language_scope


def _client(http_client):
    @asynccontextmanager
    async def client_context():
        yield http_client

    client = object.__new__(DingTalkClient)
    client.access_token = 'access-token'
    client.robot_code = 'robot-code'
    client.key = 'client-id'
    client.logger = None
    client.check_access_token = AsyncMock(return_value=True)
    client.get_access_token = AsyncMock()
    client._http_client_context = client_context
    return client


def _response(result=None):
    payload = {'success': True, 'result': result or {}}
    return type('Response', (), {'status_code': 200, 'json': lambda self: payload})()


def test_text_card_keeps_brand_when_content_updates():
    components = create_text_card_messages('surface-id', 'hello')[2]['updateComponents']['components']
    by_id = {component['id']: component for component in components}

    assert by_id['root']['children'] == ['content', 'langbot-brand']
    assert by_id['langbot-brand']['children'] == ['langbot-generated', 'langbot-brand-link']
    assert by_id['langbot-brand']['justify'] == 'spaceBetween'
    assert by_id['langbot-generated']['text'] == 'AI-generated'
    assert by_id['langbot-generated']['variant'] == 'caption'
    assert by_id['langbot-brand-link']['text'] == 'LangBot'
    assert by_id['langbot-brand-link']['variant'] == 'caption'
    assert by_id['langbot-brand-link']['icon']['url'] == 'https://langbot.app/logo-blue.png'
    assert by_id['langbot-brand-link']['onLinkClick']['functionCall'] == {
        'call': 'openUrl',
        'args': {'url': 'https://langbot.app?utm_source=dingtalk&utm_medium=bot_card&utm_campaign=langbot'},
    }
    assert update_text_card_messages('surface-id', 'done')[0]['updateDataModel']['path'] == '/content'


@pytest.mark.asyncio
async def test_create_card_for_target_uses_robot_a2ui_delivery():
    client = _client(None)
    client.create_and_deliver_ai_card = AsyncMock(return_value={})

    card, track_id = await client.create_and_card_for_target('person', 'user-1')

    assert card == {'surface_id': f'langbot-{track_id}'}
    request = client.create_and_deliver_ai_card.await_args.kwargs
    assert request['open_space_id'] == 'dtv1.card//im_robot.user-1'
    assert request['is_group'] is False
    assert request['a2ui_messages'][2]['updateComponents']['components'][0]['children'][-1] == 'langbot-brand'


@pytest.mark.asyncio
async def test_create_ai_card_uses_group_robot_delivery_model():
    post = AsyncMock(
        return_value=_response(
            {
                'outTrackId': 'track-id',
                'deliverResults': [{'spaceType': 'IM_GROUP', 'success': True}],
            }
        )
    )
    client = _client(type('HttpClient', (), {'post': post})())

    result = await client.create_and_deliver_ai_card(
        out_track_id='track-id',
        open_space_id='dtv1.card//im_group.group-id',
        is_group=True,
        a2ui_messages=create_text_card_messages('surface-id', 'hello'),
        summary='hello',
    )

    request = post.await_args
    body = request.kwargs['json']
    assert request.args[0].endswith('/v1.0/card/ai/instances/createAndDeliver')
    assert result['outTrackId'] == 'track-id'
    assert body['imGroupOpenDeliverModel'] == {'robotCode': 'robot-code'}
    assert body['imGroupOpenSpaceModel'] == {'supportForward': False}
    assert 'imRobotOpenDeliverModel' not in body
    assert 'cardTemplateId' not in body
    assert body['protocolVersion'] == '1.0'
    assert body['flowStatus'] == 'PROCESSING'
    assert all(isinstance(message, str) for message in body['a2uiMessages'])
    assert json.loads(body['a2uiMessages'][0])['createSurface']['surfaceId'] == 'surface-id'


@pytest.mark.asyncio
async def test_create_ai_card_uses_single_chat_robot_delivery_model():
    post = AsyncMock(return_value=_response({'deliverResults': [{'spaceType': 'IM_ROBOT', 'success': True}]}))
    client = _client(type('HttpClient', (), {'post': post})())

    await client.create_and_deliver_ai_card(
        out_track_id='track-id',
        open_space_id='dtv1.card//im_robot.user-id',
        is_group=False,
        a2ui_messages=create_text_card_messages('surface-id'),
    )

    body = post.await_args.kwargs['json']
    assert body['imRobotOpenDeliverModel'] == {'robotCode': 'robot-code'}
    assert body['imRobotOpenSpaceModel'] == {'supportForward': False}
    assert 'imGroupOpenDeliverModel' not in body


@pytest.mark.asyncio
async def test_update_ai_card_uses_a2ui_delta_and_idempotency_key():
    put = AsyncMock(return_value=_response({'outTrackId': 'track-id', 'flowStatus': 'FINISH'}))
    client = _client(type('HttpClient', (), {'put': put})())

    await client.update_ai_card(
        out_track_id='track-id',
        out_update_id='update-id',
        flow_status='FINISH',
        a2ui_messages=update_text_card_messages('surface-id', 'done'),
    )

    request = put.await_args
    body = request.kwargs['json']
    assert request.args[0].endswith('/v1.0/card/ai/instances/update')
    assert body['outTrackId'] == 'track-id'
    assert body['outUpdateId'] == 'update-id'
    assert body['flowStatus'] == 'FINISH'
    assert json.loads(body['a2uiMessages'][0])['updateDataModel']['path'] == '/content'


@pytest.mark.asyncio
async def test_create_ai_card_rejects_failed_delivery_result():
    post = AsyncMock(
        return_value=_response({'deliverResults': [{'spaceType': 'IM_GROUP', 'success': False, 'errorMsg': 'denied'}]})
    )
    client = _client(type('HttpClient', (), {'post': post})())

    with pytest.raises(RuntimeError, match='delivery failed'):
        await client.create_and_deliver_ai_card(
            out_track_id='track-id',
            open_space_id='dtv1.card//im_group.group-id',
            is_group=True,
            a2ui_messages=create_text_card_messages('surface-id'),
        )


def _voice_client():
    from langbot.libs.dingtalk_api.api import DingTalkClient

    client = DingTalkClient.__new__(DingTalkClient)
    client.logger = None
    client._upload_media = AsyncMock(return_value='media-1')
    client._send_robot_message = AsyncMock(return_value={'ok': True})
    return client


@pytest.mark.asyncio
async def test_send_voice_transcodes_to_ogg_and_sends_sample_audio(monkeypatch):
    from langbot.pkg.utils import audio as audio_utils
    from langbot_plugin.api.entities.builtin.platform.message import Voice

    transcode = AsyncMock(return_value=b'OggS' + b'\x00' * 32)
    monkeypatch.setattr(audio_utils, 'transcode_audio', transcode)
    client = _voice_client()
    voice = Voice(base64='data:audio/mpeg;base64,' + base64.b64encode(b'ID3' + b'\x00' * 32).decode(), length=5)

    await client.send_voice(voice, 'incoming')

    transcode.assert_awaited_once()
    assert transcode.await_args.args[1] == 'ogg'
    client._upload_media.assert_awaited_once()
    name, _body, media_type = client._upload_media.await_args.args
    assert (name, media_type) == ('voice.ogg', 'voice')
    msg_key, params, incoming = client._send_robot_message.await_args.args
    assert msg_key == 'sampleAudio'
    assert params == {'mediaId': 'media-1', 'duration': '5000'}
    assert incoming == 'incoming'


@pytest.mark.asyncio
async def test_send_voice_over_limit_is_sent_as_file(monkeypatch):
    from langbot.pkg.utils import audio as audio_utils
    from langbot_plugin.api.entities.builtin.platform.message import Voice

    monkeypatch.setattr(audio_utils, 'transcode_audio', AsyncMock())
    client = _voice_client()
    voice = Voice(base64='data:audio/ogg;base64,' + base64.b64encode(b'OggS' + b'\x00' * 32).decode(), length=90)

    await client.send_voice(voice, 'incoming')

    audio_utils.transcode_audio.assert_not_awaited()
    assert client._upload_media.await_args.args[2] == 'file'
    msg_key, params, _ = client._send_robot_message.await_args.args
    assert msg_key == 'sampleFile'
    assert params == {'mediaId': 'media-1', 'fileName': 'voice.ogg', 'fileType': 'ogg'}


@pytest.mark.asyncio
async def test_send_voice_falls_back_to_file_when_transcode_fails(monkeypatch):
    from langbot.pkg.utils import audio as audio_utils
    from langbot_plugin.api.entities.builtin.platform.message import Voice

    monkeypatch.setattr(audio_utils, 'transcode_audio', AsyncMock(side_effect=RuntimeError('no ffmpeg')))
    client = _voice_client()
    voice = Voice(base64='data:audio/mpeg;base64,' + base64.b64encode(b'ID3' + b'\x00' * 32).decode(), length=3)

    await client.send_voice(voice, 'incoming')

    assert client._upload_media.await_args.args[2] == 'file'
    msg_key, params, _ = client._send_robot_message.await_args.args
    assert msg_key == 'sampleFile'
    assert params['fileName'] == 'voice.mp3'


def test_estimate_audio_duration_reads_ogg_opus_granule_position():
    from langbot.pkg.utils import audio as audio_utils

    def page(granule: int, payload: bytes) -> bytes:
        return b'OggS\x00\x00' + granule.to_bytes(8, 'little') + b'\x00' * 12 + payload

    data = page(0, b'OpusHead' + b'\x00' * 11) + page(0, b'OpusTags') + page(48000 * 3, b'\x00' * 8)

    assert audio_utils.detect_audio_format(data) == 'opus'
    assert audio_utils.estimate_audio_duration(data) == 3.0


@pytest.mark.asyncio
async def test_extract_voice_bytes_ignores_non_audio_mime_hint():
    from langbot.pkg.utils import audio as audio_utils
    from langbot_plugin.api.entities.builtin.platform.message import Voice

    voice = Voice(base64='data:application/octet-stream;base64,' + base64.b64encode(b'unrecognized').decode())
    _, fmt = await audio_utils.extract_voice_bytes(voice)
    assert fmt == 'unknown'

    voice = Voice(base64='data:audio/mpeg;base64,' + base64.b64encode(b'unrecognized').decode())
    _, fmt = await audio_utils.extract_voice_bytes(voice)
    assert fmt == 'mp3'


@pytest.mark.asyncio
async def test_start_backs_off_when_gateway_rejects_connection(monkeypatch):
    """Rejected credentials make open_connection fail forever; retries must back off."""
    from types import SimpleNamespace

    from langbot.libs.dingtalk_api import api as dingtalk_api

    client = object.__new__(DingTalkClient)
    client.logger = SimpleNamespace(error=AsyncMock())
    attempts = []

    def open_connection():
        attempts.append(1)
        return None

    client.client = SimpleNamespace(pre_start=lambda: None, open_connection=open_connection)
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)
        if len(delays) >= 8:
            client._stopped = True

    monkeypatch.setattr(dingtalk_api.asyncio, 'sleep', fake_sleep)

    await client.start()

    assert delays == [10, 20, 40, 80, 160, 180, 180, 180]
    assert len(attempts) == 8
    last_log = client.logger.error.await_args.args[0]
    assert 'attempt 8' in last_log
    assert 'Client ID and Client Secret' in last_log
    assert 'Retrying in 180s' in last_log


def test_open_retry_delay_resets_from_initial_value():
    from langbot.libs.dingtalk_api.api import _open_retry_delay

    assert _open_retry_delay(1) == 10
    assert _open_retry_delay(10_000) == 180


def _template_response(status=200, payload=None):
    body = payload if payload is not None else {'success': True, 'result': {}}
    return type('Response', (), {'status_code': status, 'json': lambda self: body})()


@pytest.mark.asyncio
async def test_custom_template_reply_card_is_created_and_streamed_with_template_variables():
    post = AsyncMock(return_value=_template_response())
    put = AsyncMock(return_value=_template_response())
    client = _client(type('HttpClient', (), {'post': post, 'put': put})())
    client.card_template_id = 'tpl.schema'
    client.create_and_deliver_ai_card = AsyncMock()
    client.update_ai_card = AsyncMock()

    card, track_id = await client.create_and_card_for_target('group', 'cid-1', query='hi')

    assert card == {'template': True}
    assert post.await_args.args[0].endswith('/v1.0/card/instances/createAndDeliver')
    body = post.await_args.kwargs['json']
    assert body['cardTemplateId'] == 'tpl.schema'
    assert body['outTrackId'] == track_id
    assert body['openSpaceId'] == 'dtv1.card//IM_GROUP.cid-1'
    assert body['imGroupOpenDeliverModel'] == {'robotCode': 'robot-code'}
    assert 'a2uiMessages' not in body
    params = body['cardData']['cardParamMap']
    assert params['flowStatus'] == '1'
    assert params['query'] == 'hi'
    assert params['content'] == params['answer'] == params['reasoning'] == ''
    assert all(isinstance(value, str) for value in params.values())

    await client.send_card_message(card, track_id, '<think>plan</think>hello', False)
    await client.send_card_message(card, track_id, '<think>plan</think>hello world', True)

    assert put.await_args.args[0].endswith('/v1.0/card/instances')
    updates = [call.kwargs['json'] for call in put.await_args_list]
    assert [update['outTrackId'] for update in updates] == [track_id, track_id]
    assert [update['cardData']['cardParamMap']['flowStatus'] for update in updates] == ['2', '3']
    final = updates[-1]['cardData']['cardParamMap']
    assert final['answer'] == 'hello world'
    assert final['reasoning'] == '> plan'
    assert final['hasReasoning'] == 'true'
    assert 'hello world' in final['content']
    client.create_and_deliver_ai_card.assert_not_awaited()
    client.update_ai_card.assert_not_awaited()


@pytest.mark.asyncio
async def test_custom_template_single_chat_uses_robot_space():
    post = AsyncMock(return_value=_template_response())
    client = _client(type('HttpClient', (), {'post': post})())
    client.card_template_id = 'tpl.schema'

    await client.create_and_card_for_target('person', 'staff-1')

    body = post.await_args.kwargs['json']
    assert body['openSpaceId'] == 'dtv1.card//IM_ROBOT.staff-1'
    assert body['imRobotOpenDeliverModel'] == {'spaceType': 'IM_ROBOT'}
    assert 'imGroupOpenDeliverModel' not in body


@pytest.mark.asyncio
async def test_unusable_custom_template_falls_back_to_builtin_card():
    post = AsyncMock(return_value=_template_response(400, {'code': 'param.error', 'message': 'template not found'}))
    client = _client(type('HttpClient', (), {'post': post})())
    client.card_template_id = 'missing.schema'
    client.logger = type('Logger', (), {'error': AsyncMock()})()
    client.create_and_deliver_ai_card = AsyncMock(return_value={})
    client.update_ai_card = AsyncMock(return_value={})

    card, track_id = await client.create_and_card_for_target('person', 'staff-1')

    assert card == {'surface_id': f'langbot-{track_id}'}
    assert 'missing.schema' in client.logger.error.await_args.args[0]
    client.create_and_deliver_ai_card.assert_awaited_once()
    await client.send_card_message(card, track_id, 'hello', True)
    client.update_ai_card.assert_awaited_once()


@pytest.mark.asyncio
async def test_template_card_update_failure_is_raised():
    put = AsyncMock(return_value=_template_response(500, {'code': 'ServiceUnavailable', 'message': 'busy'}))
    client = _client(type('HttpClient', (), {'put': put})())

    with pytest.raises(RuntimeError, match='template card update failed'):
        await client.send_card_message({'template': True}, 'track-id', 'hello', False)


@pytest.mark.asyncio
async def test_reply_card_passes_the_user_text_as_template_query():
    client = _client(None)
    client.create_and_card_for_target = AsyncMock(return_value=({'template': True}, 'track-id'))
    incoming = type(
        'Incoming',
        (),
        {
            'conversation_type': '2',
            'conversation_id': 'cid-1',
            'sender_staff_id': 'staff-1',
            'message_type': 'text',
            'get_text_list': lambda self: ['what is LangBot'],
        },
    )()

    await client.create_and_card(incoming)

    client.create_and_card_for_target.assert_awaited_once_with('group', 'cid-1', query='what is LangBot')


@pytest.mark.asyncio
async def test_builtin_card_localizes_the_waiting_hint_and_footer():
    client = _client(None)
    client.create_and_deliver_ai_card = AsyncMock(return_value={})
    client.update_ai_card = AsyncMock(return_value={})

    with language_scope('zh_Hans'):
        card, track_id = await client.create_and_card_for_target('person', 'staff-1')

    messages = client.create_and_deliver_ai_card.await_args.kwargs['a2ui_messages']
    assert messages[1]['updateDataModel']['value'] == {'content': '正在生成回复…'}
    components = {item['id']: item for item in messages[2]['updateComponents']['components']}
    assert components['langbot-generated']['text'] == '内容由 AI 生成'

    # Every update replaces the hint, including an empty final.
    await client.send_card_message(card, track_id, '', True)
    update = client.update_ai_card.await_args.kwargs['a2ui_messages'][0]['updateDataModel']
    assert (update['path'], update['value']) == ('/content', '')
