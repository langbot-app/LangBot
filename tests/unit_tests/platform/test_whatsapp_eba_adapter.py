"""Unit coverage for the WhatsApp Omni adapter (unified webhook mode)."""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import pathlib
import time

import pytest
import yaml

from langbot.pkg.platform.adapters.whatsapp.adapter import WhatsAppAdapter
from langbot.pkg.platform.adapters.whatsapp.client import WhatsAppAPIError, WhatsAppClient
from langbot.pkg.platform.adapters.whatsapp.errors import NotSupportedError
from langbot.pkg.platform.adapters.whatsapp.event_converter import WhatsAppEventConverter
from langbot.pkg.platform.adapters.whatsapp.message_converter import WhatsAppMessageConverter
from langbot.pkg.platform.adapters.whatsapp.platform_api import PLATFORM_API_MAP
from langbot.pkg.utils import httpclient
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.runner.interaction import InteractionAction, InteractionRequest

ACCESS_TOKEN = 'test-access-token'
PHONE_NUMBER_ID = '106540352242922'
WABA_ID = '102290129340398'
VERIFY_TOKEN = 'test-verify-token'
APP_SECRET = 'test-app-secret'
PLATFORM_ROOT = pathlib.Path(__file__).parents[3] / 'src/langbot/pkg/platform'

# Minimal MP3 magic bytes so outbound audio format detection resolves.
MP3_BYTES = b'ID3\x04\x00\x00\x00\x00\x00\x00payload'


class DummyLogger(AbstractEventLogger):
    def __init__(self):
        self.lines: list[tuple[str, str]] = []

    async def info(self, text, images=None, message_session_id=None, no_throw=True):
        self.lines.append(('info', str(text)))

    async def debug(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def warning(self, text, images=None, message_session_id=None, no_throw=True):
        self.lines.append(('warning', str(text)))

    async def error(self, text, images=None, message_session_id=None, no_throw=True):
        self.lines.append(('error', str(text)))


class DummyClient:
    def __init__(self, *, on_send=None, media=(b'media-bytes', 'image/jpeg')):
        self.sent: list[dict] = []
        self.uploads: list[tuple[bytes, str, str]] = []
        self.downloads: list[dict] = []
        self.marked_read: list[str] = []
        self.streamed: list[str] = []
        self.media = media
        self.on_send = on_send

    async def send_payload(self, payload: dict) -> dict:
        if self.on_send is not None:
            self.on_send(payload)
        self.sent.append(payload)
        return {
            'messaging_product': 'whatsapp',
            'contacts': [{'input': payload.get('to') or payload.get('recipient'), 'wa_id': '16505551234'}],
            'messages': [{'id': f'wamid.sent-{len(self.sent)}'}],
        }

    async def upload_media(self, content: bytes, filename: str, mime_type: str) -> str:
        self.uploads.append((content, filename, mime_type))
        return f'media-{len(self.uploads)}'

    async def get_media_info(self, media_id: str) -> dict:
        return {'id': media_id, 'url': 'https://lookaside.test/media', 'mime_type': self.media[1]}

    async def download_media(self, media: dict, *, max_bytes: int):
        self.downloads.append(media)
        return self.media[0], media.get('mime_type') or self.media[1]

    async def stream_media(self, media_id: str, *, chunk_size: int = 64 * 1024):
        self.streamed.append(media_id)
        yield self.media[0]

    async def mark_as_read(self, message_id: str) -> dict:
        self.marked_read.append(message_id)
        return {'success': True}

    async def get_phone_number_info(self) -> dict:
        return {'display_phone_number': '15550783881', 'verified_name': 'Test', 'quality_rating': 'GREEN'}

    async def get_business_profile(self) -> dict:
        return {'data': [{'about': 'Test business'}]}

    async def list_templates(self, limit: int = 100) -> dict:
        return {'data': [{'name': 'hello_world', 'language': 'en_US', 'status': 'APPROVED'}]}


class DummyHeaders(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)


class DummyRequest:
    def __init__(self, body: bytes, signature: str | None, *, method: str = 'POST', args: dict | None = None):
        self.method = method
        self.headers = DummyHeaders({} if signature is None else {'X-Hub-Signature-256': signature})
        self.args = DummyHeaders(args or {})
        self._body = body if isinstance(body, bytes) else body.encode()

    async def get_data(self, as_text: bool = False):
        return self._body.decode() if as_text else self._body


class EventSink:
    def __init__(self):
        self.events: list[platform_events.Event] = []

    async def __call__(self, event, adapter):
        self.events.append(event)


def sign(body: bytes, secret: str = APP_SECRET) -> str:
    return 'sha256=' + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def message(**overrides) -> dict:
    payload = {
        'from': '16505551234',
        'from_user_id': 'US.13491208655302741918',
        'id': 'wamid.1',
        'timestamp': '1730000000',
        'type': 'text',
        'text': {'body': 'hello'},
    }
    payload.update(overrides)
    return payload


def value(messages=(), statuses=(), contacts=None, phone_number_id: str = PHONE_NUMBER_ID) -> dict:
    payload: dict = {
        'messaging_product': 'whatsapp',
        'metadata': {'display_phone_number': '15550783881', 'phone_number_id': phone_number_id},
    }
    if contacts is not None:
        payload['contacts'] = contacts
    if messages:
        payload['messages'] = list(messages)
    if statuses:
        payload['statuses'] = list(statuses)
    return payload


def webhook_body(*values: dict) -> bytes:
    return json.dumps(
        {
            'object': 'whatsapp_business_account',
            'entry': [
                {'id': WABA_ID, 'changes': [{'field': 'messages', 'value': item} for item in values]},
            ],
        }
    ).encode()


def build_adapter(client: DummyClient | None = None, logger: DummyLogger | None = None, **overrides) -> WhatsAppAdapter:
    config = {
        'access_token': ACCESS_TOKEN,
        'phone_number_id': PHONE_NUMBER_ID,
        'waba_id': WABA_ID,
        'verify_token': VERIFY_TOKEN,
        'app_secret': APP_SECRET,
        **overrides,
    }
    adapter = WhatsAppAdapter(config, logger or DummyLogger())
    dummy = client if client is not None else DummyClient()
    adapter.client = dummy
    adapter.event_converter.client = dummy
    return adapter


async def dispatch(adapter: WhatsAppAdapter, body: bytes, signature: str | None = None, **kwargs):
    request = DummyRequest(body, sign(body) if signature is None else signature, **kwargs)
    response = await adapter.handle_unified_webhook('bot-uuid', '', request)
    pending = list(adapter.background_tasks)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    return response


def manifest() -> dict:
    return yaml.safe_load((PLATFORM_ROOT / 'adapters/whatsapp/manifest.yaml').read_text(encoding='utf-8'))


# ---- Manifest and construction ----


def test_manifest_is_discoverable_and_declares_the_webhook_url():
    data = manifest()
    assert data['metadata']['name'] == 'whatsapp-omni'
    assert data['execution']['python'] == {'path': './adapter.py', 'attr': 'WhatsAppAdapter'}
    assert (PLATFORM_ROOT / 'adapters/whatsapp' / data['metadata']['icon']).is_file()
    assert any(item['type'] == 'webhook-url' for item in data['spec']['config'])
    assert set(data['spec']['help_links']) == {'zh', 'en', 'ja'}
    required = {item['name'] for item in data['spec']['config'] if item['required']}
    assert required == {'access_token', 'phone_number_id', 'waba_id', 'verify_token', 'app_secret'}


def test_adapter_requires_credentials():
    with pytest.raises(ValueError, match='access_token'):
        WhatsAppAdapter(config={'app_secret': APP_SECRET}, logger=DummyLogger())


def test_supported_events_and_apis_match_the_manifest():
    adapter = build_adapter()
    assert adapter.get_supported_events() == manifest()['spec']['supported_events']
    manifest_apis = manifest()['spec']['supported_apis']
    assert adapter.get_supported_apis() == manifest_apis['required'] + manifest_apis['optional']


def test_platform_api_map_matches_the_manifest():
    assert set(PLATFORM_API_MAP) == {item['action'] for item in manifest()['spec']['platform_specific_apis']}


async def test_streaming_is_not_supported():
    adapter = build_adapter()
    assert await adapter.is_stream_output_supported() is False


# ---- Webhook security ----


async def test_verification_handshake_echoes_the_challenge():
    adapter = build_adapter()
    response = await adapter.handle_unified_webhook(
        'bot',
        '',
        DummyRequest(
            b'',
            None,
            method='GET',
            args={'hub.mode': 'subscribe', 'hub.verify_token': VERIFY_TOKEN, 'hub.challenge': '1158201444'},
        ),
    )
    assert response.status_code == 200
    assert await response.get_data(as_text=True) == '1158201444'


async def test_verification_handshake_rejects_a_wrong_token():
    adapter = build_adapter()
    response = await adapter.handle_unified_webhook(
        'bot',
        '',
        DummyRequest(
            b'',
            None,
            method='GET',
            args={'hub.mode': 'subscribe', 'hub.verify_token': 'nope', 'hub.challenge': '1'},
        ),
    )
    assert response.status_code == 403


async def test_webhook_rejects_missing_and_invalid_signature():
    adapter = build_adapter()
    body = webhook_body(value(messages=[message()]))
    assert (await adapter.handle_unified_webhook('bot', '', DummyRequest(body, None))).status_code == 401
    assert (await adapter.handle_unified_webhook('bot', '', DummyRequest(body, 'bogus'))).status_code == 401
    assert (
        await adapter.handle_unified_webhook('bot', '', DummyRequest(body, sign(body, 'other-secret')))
    ).status_code == 401


async def test_non_ascii_signature_and_verify_token_are_rejected_not_crashed():
    adapter = build_adapter()
    body = webhook_body(value(messages=[message()]))
    assert (await adapter.handle_unified_webhook('bot', '', DummyRequest(body, 'sha256=é'))).status_code == 401
    response = await adapter.handle_unified_webhook(
        'bot',
        '',
        DummyRequest(b'', None, method='GET', args={'hub.mode': 'subscribe', 'hub.verify_token': 'é'}),
    )
    assert response.status_code == 403


async def test_webhook_rejects_an_oversized_body():
    adapter = build_adapter()
    body = b'x' * (4 * 1024 * 1024 + 1)
    response = await adapter.handle_unified_webhook('bot', '', DummyRequest(body, sign(body)))
    assert response.status_code == 413


async def test_webhook_ignores_another_phone_number_id():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.EBAEvent, sink)

    response = await dispatch(adapter, webhook_body(value(messages=[message()], phone_number_id='999')))

    assert response.status_code == 200
    assert sink.events == []


async def test_webhook_answers_an_unknown_object():
    adapter = build_adapter()
    body = json.dumps({'object': 'page'}).encode()
    assert (await dispatch(adapter, body)).status_code == 200


# ---- Inbound conversion ----


async def test_text_message_becomes_message_received():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)
    contacts = [{'profile': {'name': 'Sheena Nelson'}, 'wa_id': '16505551234', 'user_id': 'US.1'}]

    response = await dispatch(adapter, webhook_body(value(messages=[message()], contacts=contacts)))

    assert response.status_code == 200
    assert len(sink.events) == 1
    event = sink.events[0]
    assert isinstance(event, platform_events.MessageReceivedEvent)
    assert event.adapter_name == 'whatsapp-omni'
    assert event.chat_type == platform_entities.ChatType.PRIVATE
    assert event.chat_id == '16505551234'
    assert event.group is None
    assert event.message_id == 'wamid.1'
    assert event.sender.id == '16505551234'
    assert event.sender.nickname == 'Sheena Nelson'
    assert [type(component) for component in event.message_chain] == [platform_message.Source, platform_message.Plain]
    assert event.message_chain[1].text == 'hello'


async def test_legacy_listener_receives_a_friend_message():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.FriendMessage, sink)

    await dispatch(adapter, webhook_body(value(messages=[message()])))

    assert len(sink.events) == 1
    assert sink.events[0].sender.id == '16505551234'


async def test_reply_context_becomes_a_quote_component():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)

    await dispatch(adapter, webhook_body(value(messages=[message(context={'id': 'wamid.origin', 'from': '1555'})])))

    chain = sink.events[0].message_chain
    assert [type(component) for component in chain] == [
        platform_message.Source,
        platform_message.Quote,
        platform_message.Plain,
    ]
    assert chain[1].id == 'wamid.origin'


async def test_bsuid_sender_is_used_when_the_phone_number_is_absent():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)

    await dispatch(adapter, webhook_body(value(messages=[message(**{'from': None})])))

    assert sink.events[0].chat_id == 'US.13491208655302741918'


async def test_group_message_uses_group_chat_identity():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)

    await dispatch(adapter, webhook_body(value(messages=[message(group_id='group-1')])))

    event = sink.events[0]
    assert event.chat_type == platform_entities.ChatType.GROUP
    assert event.chat_id == 'group-1'
    assert event.group.id == 'group-1'
    assert event.sender.id == '16505551234'


async def test_image_message_is_downloaded_and_inlined():
    client = DummyClient(media=(b'jpeg-bytes', 'image/jpeg'))
    adapter = build_adapter(client)
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)

    await dispatch(
        adapter,
        webhook_body(
            value(
                messages=[
                    message(
                        type='image',
                        image={'id': 'media-1', 'mime_type': 'image/jpeg', 'sha256': 'x'},
                        text=None,
                    )
                ]
            )
        ),
    )

    image = sink.events[0].message_chain[1]
    assert isinstance(image, platform_message.Image)
    assert image.base64 == f'data:image/jpeg;base64,{base64.b64encode(b"jpeg-bytes").decode()}'
    assert client.downloads[0]['id'] == 'media-1'


async def test_media_types_map_to_their_components():
    adapter = build_adapter(DummyClient(media=(b'bytes', 'application/octet-stream')))
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)

    for kind, payload in (
        ('audio', {'id': 'm', 'mime_type': 'audio/ogg'}),
        ('video', {'id': 'm', 'mime_type': 'video/mp4'}),
        ('document', {'id': 'm', 'mime_type': 'application/pdf', 'filename': 'invoice.pdf'}),
        ('sticker', {'id': 'm', 'mime_type': 'image/webp'}),
    ):
        await dispatch(
            adapter,
            webhook_body(value(messages=[message(id=f'wamid.{kind}', type=kind, **{kind: payload})])),
        )

    components = [event.message_chain[1] for event in sink.events]
    assert isinstance(components[0], platform_message.Voice)
    assert isinstance(components[1], platform_message.File)
    assert components[1].name == 'whatsapp-m.mp4'
    assert isinstance(components[2], platform_message.File)
    assert components[2].name == 'invoice.pdf'
    assert isinstance(components[3], platform_message.Image)


async def test_media_that_cannot_be_downloaded_is_deferred_by_id():
    class FailingClient(DummyClient):
        async def download_media(self, media, *, max_bytes):
            raise WhatsAppAPIError(0, 'media_download_failed', 'expired')

    adapter = build_adapter(FailingClient())
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)

    await dispatch(adapter, webhook_body(value(messages=[message(type='document', document={'id': 'media-9'})])))

    component = sink.events[0].message_chain[1]
    assert isinstance(component, platform_message.File)
    assert component.id == 'media-9'
    assert not component.base64


async def test_deferred_media_is_streamed_by_the_adapter():
    adapter = build_adapter()
    chunks = [chunk async for chunk in adapter.open_file_stream('media-9')]
    assert b''.join(chunks) == b'media-bytes'
    assert adapter.client.streamed == ['media-9']


async def test_location_and_contacts_stay_readable():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)

    await dispatch(
        adapter,
        webhook_body(
            value(
                messages=[
                    message(
                        id='wamid.loc',
                        type='location',
                        location={'latitude': 1.5, 'longitude': 2.5, 'name': 'Office', 'address': 'Street'},
                    ),
                    message(
                        id='wamid.contacts',
                        type='contacts',
                        contacts=[{'name': {'formatted_name': 'Ada Lovelace'}}],
                    ),
                ]
            )
        ),
    )

    assert 'Office' in sink.events[0].message_chain[1].text
    assert 'Ada Lovelace' in sink.events[1].message_chain[1].text


async def test_reaction_becomes_a_message_reaction_event():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReactionEvent, sink)

    await dispatch(
        adapter,
        webhook_body(
            value(
                messages=[
                    message(id='wamid.r1', type='reaction', reaction={'message_id': 'wamid.origin', 'emoji': '👍'}),
                    message(id='wamid.r2', type='reaction', reaction={'message_id': 'wamid.origin', 'emoji': ''}),
                ]
            )
        ),
    )

    added, removed = sink.events
    assert added.message_id == 'wamid.origin'
    assert added.reaction == '👍'
    assert added.is_add is True
    assert removed.is_add is False


async def test_interactive_protocol_reply_becomes_an_interaction_callback():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.InteractionCallbackEvent, sink)

    await dispatch(
        adapter,
        webhook_body(
            value(
                messages=[
                    message(
                        type='interactive',
                        context={'id': 'wamid.sent-1', 'from': '15550783881'},
                        interactive={'type': 'button_reply', 'button_reply': {'id': 'lbi:token-1:a:0', 'title': 'Yes'}},
                    )
                ]
            )
        ),
    )

    event = sink.events[0]
    assert isinstance(event, platform_events.InteractionCallbackEvent)
    assert event.callback_token == 'token-1'
    assert event.raw_submission == {'callback_token': 'token-1', 'action_ref': 0}
    assert event.actor_id == '16505551234'
    assert event.target_type == 'person'
    assert event.target_id == '16505551234'


async def test_interactive_callback_uses_the_stored_delivery_target():
    adapter = build_adapter()
    adapter._remember_interaction_target('wamid.sent-1', 'person', '16505551234')
    sink = EventSink()
    adapter.register_listener(platform_events.InteractionCallbackEvent, sink)

    await dispatch(
        adapter,
        webhook_body(
            value(
                messages=[
                    message(
                        type='interactive',
                        context={'id': 'wamid.sent-1'},
                        interactive={'type': 'list_reply', 'list_reply': {'id': 'lbi:token-2:f:0:1', 'title': 'Row'}},
                    )
                ]
            )
        ),
    )

    event = sink.events[0]
    assert event.raw_submission == {'callback_token': 'token-2', 'field_ref': 0, 'option_ref': 1}
    assert (event.target_type, event.target_id) == ('person', '16505551234')


async def test_foreign_interactive_reply_becomes_a_message():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)

    await dispatch(
        adapter,
        webhook_body(
            value(
                messages=[
                    message(
                        type='interactive',
                        interactive={
                            'type': 'button_reply',
                            'button_reply': {'id': 'cancel-button', 'title': 'Cancel'},
                        },
                    )
                ]
            )
        ),
    )

    event = sink.events[0]
    assert isinstance(event, platform_events.MessageReceivedEvent)
    assert event.message_chain[1].text == 'Cancel'


async def test_template_button_reply_becomes_a_message():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)

    await dispatch(
        adapter,
        webhook_body(value(messages=[message(type='button', button={'payload': 'stop', 'text': 'Stop'})])),
    )

    assert sink.events[0].message_chain[1].text == 'Stop'


async def test_order_and_system_stay_platform_specific():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.PlatformSpecificEvent, sink)

    await dispatch(
        adapter,
        webhook_body(
            value(
                messages=[
                    message(id='wamid.order', type='order', order={'catalog_id': 'c1'}),
                    message(id='wamid.system', type='system', system={'body': 'changed number'}),
                    message(
                        id='wamid.unsupported',
                        type='unsupported',
                        errors=[{'code': 131052, 'title': 'Media file size too big'}],
                    ),
                ]
            )
        ),
    )

    assert [event.action for event in sink.events] == [
        'whatsapp.order',
        'whatsapp.system',
        'whatsapp.unsupported',
    ]
    assert sink.events[0].data['chat_id'] == '16505551234'


async def test_status_becomes_a_platform_specific_event():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.PlatformSpecificEvent, sink)

    await dispatch(
        adapter,
        webhook_body(
            value(
                statuses=[
                    {
                        'id': 'wamid.sent-1',
                        'status': 'delivered',
                        'timestamp': '1730000001',
                        'recipient_id': '16505551234',
                        'conversation': {'id': 'conv-1'},
                    }
                ]
            )
        ),
    )

    event = sink.events[0]
    assert event.action == 'whatsapp.status'
    assert event.data['message_id'] == 'wamid.sent-1'
    assert event.data['status'] == 'delivered'
    assert event.data['recipient_id'] == '16505551234'
    assert event.data['conversation'] == {'id': 'conv-1'}


async def test_late_status_webhook_does_not_move_a_message_backwards():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.PlatformSpecificEvent, sink)

    await dispatch(
        adapter,
        webhook_body(
            value(
                statuses=[
                    {'id': 'wamid.sent-1', 'status': 'read', 'timestamp': '2', 'recipient_id': '16505551234'},
                    {'id': 'wamid.sent-1', 'status': 'sent', 'timestamp': '1', 'recipient_id': '16505551234'},
                    {'id': 'wamid.sent-1', 'status': 'failed', 'timestamp': '3', 'recipient_id': '16505551234'},
                ]
            )
        ),
    )

    assert [event.data['status'] for event in sink.events] == ['read', 'failed']


async def test_duplicate_delivery_is_dropped():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)
    body = webhook_body(value(messages=[message()]))

    await dispatch(adapter, body)
    await dispatch(adapter, body)

    assert len(sink.events) == 1


async def test_dispatcher_prefers_the_most_specific_listener():
    adapter = build_adapter()
    calls: list[str] = []

    async def wildcard(event, _adapter):
        calls.append('event')

    async def eba(event, _adapter):
        calls.append('eba')

    async def specific(event, _adapter):
        calls.append('message.received')

    adapter.register_listener(platform_events.Event, wildcard)
    adapter.register_listener(platform_events.EBAEvent, eba)
    adapter.register_listener(platform_events.MessageReceivedEvent, specific)

    event = await WhatsAppEventConverter().target2yiri(message())
    await adapter._dispatch_eba_event(event)
    assert calls == ['message.received']

    adapter.unregister_listener(platform_events.MessageReceivedEvent, specific)
    await adapter._dispatch_eba_event(event)
    assert calls == ['message.received', 'eba']


# ---- Outbound ----


async def test_outbound_chain_splits_into_requests():
    chain = platform_message.MessageChain(
        [
            platform_message.Source(id='wamid.1', time=datetime.datetime.now()),
            platform_message.Plain(text='hello'),
            platform_message.At(target='16505551234', display='Alice'),
            platform_message.Quote(id='wamid.origin', origin=platform_message.MessageChain([])),
            platform_message.Image(url='https://example.test/a.png'),
        ]
    )

    messages = await WhatsAppMessageConverter.yiri2target(chain)

    assert [item.type for item in messages] == ['text', 'image']
    assert messages[0].body == {'body': 'hello@Alice'}
    assert messages[0].context_message_id == 'wamid.origin'
    assert messages[1].body == {'link': 'https://example.test/a.png'}


async def test_long_text_is_split_at_the_whatsapp_limit():
    chain = platform_message.MessageChain([platform_message.Plain(text='x' * 5000)])
    messages = await WhatsAppMessageConverter.yiri2target(chain)
    assert [len(item.body['body']) for item in messages] == [4096, 904]


async def test_unsupported_component_is_rejected():
    chain = platform_message.MessageChain([platform_message.WeChatEmoji(emoji_md5='a', emoji_size=1)])
    with pytest.raises(NotSupportedError):
        await WhatsAppMessageConverter.yiri2target(chain)


async def test_id_only_media_is_sent_by_media_id():
    client = DummyClient()
    adapter = build_adapter(client)
    chain = platform_message.MessageChain([platform_message.File(id='media-9', name='clip.mp4', size=0)])

    await adapter.send_message('person', '16505551234', chain)

    assert client.sent[0]['document'] == {'filename': 'clip.mp4', 'id': 'media-9'}
    assert client.uploads == []


async def test_headerless_image_base64_gets_a_sniffed_mime():
    client = DummyClient()
    adapter = build_adapter(client)
    png = b'\x89PNG\r\n\x1a\n' + b'rest'
    chain = platform_message.MessageChain([platform_message.Image(base64=base64.b64encode(png).decode())])

    await adapter.send_message('person', '16505551234', chain)

    assert client.uploads[0][2] == 'image/png'


async def test_data_url_in_the_url_attribute_is_not_sent_as_a_link():
    client = DummyClient()
    adapter = build_adapter(client)
    png = b'\x89PNG\r\n\x1a\n' + b'rest'
    chain = platform_message.MessageChain(
        [platform_message.Image(url=f'data:image/png;base64,{base64.b64encode(png).decode()}')]
    )

    await adapter.send_message('person', '16505551234', chain)

    assert 'link' not in client.sent[0]['image']
    assert client.sent[0]['image']['id'] == 'media-1'
    assert client.uploads[0][0] == png


async def test_send_message_uploads_media_and_returns_the_wamid():
    client = DummyClient()
    adapter = build_adapter(client)
    chain = platform_message.MessageChain(
        [
            platform_message.Plain(text='look'),
            platform_message.Image(base64=f'data:image/png;base64,{base64.b64encode(b"png").decode()}'),
            platform_message.Voice(base64=base64.b64encode(MP3_BYTES).decode()),
            platform_message.File(name='report.pdf', base64=base64.b64encode(b'pdf').decode()),
        ]
    )

    result = await adapter.send_message('person', '16505551234', chain)

    assert [payload['type'] for payload in client.sent] == ['text', 'image', 'audio', 'document']
    assert [upload[2] for upload in client.uploads] == ['image/png', 'audio/mpeg', 'application/pdf']
    assert client.sent[1]['image']['id'] == 'media-1'
    assert client.sent[3]['document']['filename'] == 'report.pdf'
    assert result.message_id == 'wamid.sent-4'
    assert result.raw['message_id'] == 'wamid.sent-4'


async def test_reply_message_quotes_the_origin():
    client = DummyClient()
    adapter = build_adapter(client)
    event = await WhatsAppEventConverter().target2yiri(message())

    await adapter.reply_message(event, platform_message.MessageChain([platform_message.Plain(text='pong')]), True)

    assert client.sent[0]['context'] == {'message_id': 'wamid.1'}
    assert client.sent[0]['to'] == '16505551234'


async def test_reply_message_without_a_target_is_rejected():
    adapter = build_adapter()
    with pytest.raises(NotSupportedError):
        await adapter.reply_message(
            platform_events.FriendMessage(
                sender=platform_entities.Friend(id='', nickname='', remark=''),
                message_chain=platform_message.MessageChain([]),
            ),
            platform_message.MessageChain([platform_message.Plain(text='x')]),
        )


async def test_bsuid_target_uses_the_recipient_field():
    client = DummyClient()
    adapter = build_adapter(client)

    for target in ('US.13491208655302741918', 'GB.5582910384756', 'US.ENT.11815799212886844830'):
        await adapter.send_message('person', target, platform_message.MessageChain([platform_message.Plain(text='hi')]))

    for payload in client.sent:
        assert 'to' not in payload
        assert payload['recipient'].startswith(('US.', 'GB.'))


async def test_phone_number_target_uses_the_to_field():
    client = DummyClient()
    adapter = build_adapter(client)

    await adapter.send_message(
        'person', '16505551234', platform_message.MessageChain([platform_message.Plain(text='hi')])
    )

    assert client.sent[0]['to'] == '16505551234'
    assert 'recipient' not in client.sent[0]


async def test_group_target_uses_the_group_recipient_type():
    client = DummyClient()
    adapter = build_adapter(client)

    await adapter.send_message('group', 'group-1', platform_message.MessageChain([platform_message.Plain(text='hi')]))

    assert client.sent[0]['recipient_type'] == 'group'
    assert client.sent[0]['to'] == 'group-1'


# ---- Customer service window ----


async def test_closed_window_sends_the_configured_template():
    client = DummyClient()
    adapter = build_adapter(client, fallback_template_name='hello_world', fallback_template_language='zh_CN')
    adapter._remember_inbound('16505551234', 1730000000)

    await adapter.send_message(
        'person', '16505551234', platform_message.MessageChain([platform_message.Plain(text='late')])
    )

    assert client.sent[0]['type'] == 'template'
    assert client.sent[0]['template']['name'] == 'hello_world'
    assert client.sent[0]['template']['language'] == {'code': 'zh_CN'}
    assert client.sent[0]['template']['components'][0]['parameters'][0]['text'] == 'late'


async def test_template_without_variables_is_retried_without_parameters():
    def reject_parameters(payload):
        if payload['type'] == 'template' and 'components' in payload['template']:
            raise WhatsAppAPIError(132000, 'template_error', 'parameter count mismatch')

    client = DummyClient(on_send=reject_parameters)
    adapter = build_adapter(client, fallback_template_name='hello_world')
    adapter._remember_inbound('16505551234', 1730000000)

    await adapter.send_message(
        'person', '16505551234', platform_message.MessageChain([platform_message.Plain(text='late')])
    )

    assert len(client.sent) == 1
    assert 'components' not in client.sent[0]['template']


async def test_template_fallback_does_not_retry_on_an_unrelated_error():
    attempts: list[str] = []

    def reject_everything(payload):
        attempts.append(payload['type'])
        raise WhatsAppAPIError(130429, 'rate_limit', 'too many messages')

    client = DummyClient(on_send=reject_everything)
    adapter = build_adapter(client, fallback_template_name='hello_world')
    adapter._remember_inbound('16505551234', 1730000000)

    with pytest.raises(WhatsAppAPIError) as excinfo:
        await adapter.send_message(
            'person', '16505551234', platform_message.MessageChain([platform_message.Plain(text='late')])
        )

    assert excinfo.value.code == 130429
    assert attempts == ['template']
    assert client.sent == []


async def test_reengagement_error_falls_back_to_the_template():
    def reject_free_form(payload):
        if payload['type'] != 'template':
            raise WhatsAppAPIError(131047, 're_engagement_message', 'outside the window')

    client = DummyClient(on_send=reject_free_form)
    adapter = build_adapter(client, fallback_template_name='hello_world')

    await adapter.send_message(
        'person', '16505551234', platform_message.MessageChain([platform_message.Plain(text='hi')])
    )

    assert [payload['type'] for payload in client.sent] == ['template']


async def test_reengagement_error_without_a_template_is_raised():
    def reject_free_form(payload):
        raise WhatsAppAPIError(131047, 're_engagement_message', 'outside the window')

    adapter = build_adapter(DummyClient(on_send=reject_free_form))
    with pytest.raises(WhatsAppAPIError):
        await adapter.send_message(
            'person', '16505551234', platform_message.MessageChain([platform_message.Plain(text='hi')])
        )


async def test_open_window_sends_a_free_form_message():
    client = DummyClient()
    adapter = build_adapter(client, fallback_template_name='hello_world')
    adapter._remember_inbound('16505551234', time.time())

    await adapter.send_message(
        'person', '16505551234', platform_message.MessageChain([platform_message.Plain(text='hi')])
    )

    assert client.sent[0]['type'] == 'text'


# ---- Interactions and pass-through ----


async def test_send_interaction_encodes_the_callback_token():
    client = DummyClient()
    adapter = build_adapter(client)
    request = InteractionRequest(
        kind='confirmation',
        title='Your booking',
        description='Confirm the workshop?',
        actions=[InteractionAction(id='yes', label='Yes'), InteractionAction(id='no', label='No')],
    )

    handle = await adapter.send_interaction('person', '16505551234', request, 'token-1')

    interactive = client.sent[0]['interactive']
    assert interactive['type'] == 'button'
    assert interactive['header'] == {'type': 'text', 'text': 'Your booking'}
    assert [button['reply']['id'] for button in interactive['action']['buttons']] == [
        'lbi:token-1:a:0',
        'lbi:token-1:a:1',
    ]
    assert handle.message_id == 'wamid.sent-1'
    assert adapter.interaction_target({'context': {'id': 'wamid.sent-1'}}) == ('person', '16505551234')


async def test_send_interaction_renders_a_select_field_as_a_list():
    from langbot_plugin.api.entities.builtin.runner.interaction import InteractionField, InteractionOption

    client = DummyClient()
    adapter = build_adapter(client)
    request = InteractionRequest(
        kind='choice',
        title='Pick one',
        fields=[
            InteractionField(
                id='choice',
                label='Shipping',
                type='select',
                options=[InteractionOption(value='express', label='Express', description='Next day')],
            )
        ],
    )

    await adapter.send_interaction('person', '16505551234', request, 'token-2')

    interactive = client.sent[0]['interactive']
    assert interactive['type'] == 'list'
    assert interactive['action']['button'] == 'Shipping'
    row = interactive['action']['sections'][0]['rows'][0]
    assert row == {'id': 'lbi:token-2:f:0:0', 'title': 'Express', 'description': 'Next day'}


def test_interaction_capabilities_match_whatsapp():
    capabilities = build_adapter().get_interaction_capabilities()
    assert capabilities['field_types'] == ['select']
    assert capabilities['max_actions'] == 3
    assert capabilities['max_options'] == 10
    assert capabilities['supports_updates'] is False
    assert capabilities['text_fallback'] is True


async def test_send_interaction_refuses_a_group_target():
    adapter = build_adapter()
    request = InteractionRequest(
        kind='confirmation', title='Confirm', actions=[InteractionAction(id='yes', label='Yes')]
    )

    with pytest.raises(NotSupportedError):
        await adapter.send_interaction('group', 'group-1', request, 'token-1')


async def test_send_interaction_refuses_a_closed_window():
    adapter = build_adapter()
    adapter._remember_inbound('16505551234', 1730000000)
    request = InteractionRequest(
        kind='confirmation', title='Confirm', actions=[InteractionAction(id='yes', label='Yes')]
    )

    with pytest.raises(WhatsAppAPIError) as excinfo:
        await adapter.send_interaction('person', '16505551234', request, 'token-1')

    assert excinfo.value.code == 131047


async def test_call_platform_api_dispatches_and_rejects_unknown_actions():
    adapter = build_adapter()

    assert (await adapter.call_platform_api('get_phone_number_info', {}))['verified_name'] == 'Test'
    assert (await adapter.call_platform_api('mark_as_read', {'message_id': 'wamid.1'}))['success'] is True
    assert adapter.client.marked_read == ['wamid.1']
    with pytest.raises(NotSupportedError):
        await adapter.call_platform_api('not_a_whatsapp_action', {})


async def test_call_platform_api_sends_a_template():
    client = DummyClient()
    adapter = build_adapter(client)

    await adapter.call_platform_api(
        'send_template', {'to': '16505551234', 'name': 'hello_world', 'language': 'en_US', 'body_parameters': ['Ada']}
    )

    assert client.sent[0]['type'] == 'template'
    assert client.sent[0]['template']['components'][0]['parameters'][0]['text'] == 'Ada'


async def test_call_platform_api_validates_interactive_limits():
    adapter = build_adapter()
    with pytest.raises(ValueError, match='reply buttons'):
        await adapter.call_platform_api(
            'send_interactive_buttons',
            {'to': '16505551234', 'body': 'Pick', 'buttons': [{'id': str(index)} for index in range(4)]},
        )
    with pytest.raises(ValueError, match='requires body'):
        await adapter.call_platform_api('send_interactive_buttons', {'to': '16505551234', 'buttons': [{'id': 'a'}]})


async def test_upload_file_returns_a_media_id():
    adapter = build_adapter()
    assert await adapter.upload_file(b'pdf', 'report.pdf') == 'media-1'
    assert adapter.client.uploads[0][2] == 'application/pdf'


async def test_get_file_url_is_not_supported():
    adapter = build_adapter()
    with pytest.raises(NotSupportedError):
        await adapter.get_file_url('media-1')


# ---- Lifecycle ----


async def test_kill_clears_state_and_cancels_tasks():
    adapter = build_adapter()
    started = asyncio.Event()

    async def blocking_listener(event, _adapter):
        started.set()
        await asyncio.Event().wait()

    adapter.register_listener(platform_events.EBAEvent, blocking_listener)
    body = webhook_body(value(messages=[message()]))
    await adapter.handle_unified_webhook('bot', '', DummyRequest(body, sign(body)))
    await asyncio.wait_for(started.wait(), timeout=5)
    pending = list(adapter.background_tasks)
    assert pending
    assert 'wamid.1' in adapter._dedupe

    assert await adapter.kill() is True
    assert adapter.background_tasks == set()
    assert all(task.done() for task in pending)
    assert not adapter._dedupe
    assert not adapter._last_inbound


# ---- Graph API client ----


class FakeContent:
    def __init__(self, body: bytes):
        self._body = body

    async def iter_chunked(self, size):
        step = size or 1
        for index in range(0, len(self._body), step):
            yield self._body[index : index + step]


class FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b'{}', headers: dict | None = None):
        self.status = status
        self._body = body
        self.headers = headers or {}
        self.content = FakeContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def _next(self, method, url, kwargs):
        self.calls.append({'method': method, 'url': url, **kwargs})
        return self.responses.pop(0) if self.responses else FakeResponse()

    def request(self, method, url, **kwargs):
        return self._next(method, url, kwargs)

    def get(self, url, **kwargs):
        return self._next('GET', url, kwargs)


def build_client(monkeypatch, *responses) -> tuple[WhatsAppClient, FakeSession]:
    session = FakeSession(*responses)
    monkeypatch.setattr(httpclient, 'get_session', lambda **kwargs: session)
    return WhatsAppClient(ACCESS_TOKEN, PHONE_NUMBER_ID, waba_id=WABA_ID), session


async def test_client_maps_a_graph_error_to_an_api_error(monkeypatch):
    body = json.dumps({'error': {'code': 131047, 'type': 'OAuthException', 'message': 're-engagement'}}).encode()
    client, session = build_client(monkeypatch, FakeResponse(status=400, body=body))

    with pytest.raises(WhatsAppAPIError) as excinfo:
        await client.send_payload({'messaging_product': 'whatsapp'})

    assert excinfo.value.code == 131047
    assert excinfo.value.status == 400
    assert session.calls[0]['url'].endswith(f'/{PHONE_NUMBER_ID}/messages')
    assert session.calls[0]['headers']['Authorization'] == f'Bearer {ACCESS_TOKEN}'


async def test_client_download_resolves_the_url_through_the_graph_api(monkeypatch):
    info = json.dumps({'url': 'https://lookaside.test/media', 'mime_type': 'image/png'}).encode()
    media = FakeResponse(body=b'png-bytes', headers={'Content-Type': 'image/png; charset=binary'})
    client, session = build_client(monkeypatch, FakeResponse(body=info), media)

    content, mime_type = await client.download_media(
        {'id': 'media-1', 'url': 'https://attacker.test/x'}, max_bytes=1024
    )

    assert content == b'png-bytes'
    assert mime_type == 'image/png'
    # The payload URL is never used, so the access token only reaches Meta's own hosts.
    assert session.calls[1]['url'] == 'https://lookaside.test/media'
    assert all('attacker.test' not in call['url'] for call in session.calls)


async def test_client_upload_returns_the_media_id(monkeypatch):
    client, session = build_client(monkeypatch, FakeResponse(body=json.dumps({'id': 'media-7'}).encode()))

    assert await client.upload_media(b'png', 'a.png', 'image/png') == 'media-7'
    assert session.calls[0]['url'].endswith(f'/{PHONE_NUMBER_ID}/media')


async def test_client_list_templates_requires_the_business_account(monkeypatch):
    client = WhatsAppClient(ACCESS_TOKEN, PHONE_NUMBER_ID)
    with pytest.raises(WhatsAppAPIError):
        await client.list_templates()


# ---- Remaining platform actions ----


async def test_call_platform_api_covers_the_read_only_actions():
    adapter = build_adapter()

    media = await adapter.call_platform_api('get_media_url', {'media_id': 'media-1'})
    assert media['url'] == 'https://lookaside.test/media'
    assert (await adapter.call_platform_api('get_business_profile', {}))['data'][0]['about'] == 'Test business'
    assert (await adapter.call_platform_api('list_templates', {'limit': 10}))['data'][0]['name'] == 'hello_world'
    with pytest.raises(ValueError, match='media_id'):
        await adapter.call_platform_api('get_media_url', {})


# ---- Manifest-driven configuration ----


def test_adapter_accepts_a_configuration_built_from_the_manifest():
    fields = manifest()['spec']['config']
    config = {}
    for item in fields:
        if item['type'] == 'webhook-url':
            continue
        config[item['name']] = item['default'] if item['default'] != '' else f'value-{item["name"]}'
    adapter = WhatsAppAdapter(config, DummyLogger())

    assert adapter.bot_account_id == config['phone_number_id']
    assert adapter.client.graph_api_version == 'v27.0'
    assert adapter.client.waba_id == config['waba_id']
    assert adapter.event_converter.max_media_bytes == 10485760


# ---- Webhook branches ----


async def test_webhook_rejects_malformed_json():
    adapter = build_adapter()
    body = b'{not json'
    assert (await adapter.handle_unified_webhook('bot', '', DummyRequest(body, sign(body)))).status_code == 400


async def test_webhook_answers_an_empty_change_list():
    adapter = build_adapter()
    body = json.dumps({'object': 'whatsapp_business_account', 'entry': []}).encode()
    assert (await dispatch(adapter, body)).status_code == 200


async def test_webhook_ignores_a_non_messages_change_field():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.EBAEvent, sink)
    body = json.dumps(
        {
            'object': 'whatsapp_business_account',
            'entry': [{'id': WABA_ID, 'changes': [{'field': 'message_template_status_update', 'value': {}}]}],
        }
    ).encode()

    assert (await dispatch(adapter, body)).status_code == 200
    assert sink.events == []


async def test_webhook_applies_backpressure_when_the_task_limit_is_reached():
    adapter = build_adapter()
    adapter.background_tasks = {asyncio.get_running_loop().create_future() for _ in range(100)}
    body = webhook_body(value(messages=[message()]))

    try:
        assert (await adapter.handle_unified_webhook('bot', '', DummyRequest(body, sign(body)))).status_code == 503
    finally:
        for pending in adapter.background_tasks:
            pending.cancel()


async def test_webhook_dispatches_every_change_in_a_batched_payload():
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, sink)
    body = json.dumps(
        {
            'object': 'whatsapp_business_account',
            'entry': [
                {'id': WABA_ID, 'changes': [{'field': 'messages', 'value': value(messages=[message(id='wamid.a')])}]},
                {'id': WABA_ID, 'changes': [{'field': 'messages', 'value': value(messages=[message(id='wamid.b')])}]},
            ],
        }
    ).encode()

    assert (await dispatch(adapter, body)).status_code == 200
    assert [event.message_id for event in sink.events] == ['wamid.a', 'wamid.b']


# ---- Outbound branches ----


async def test_outbound_text_components_merge_into_one_message():
    chain = platform_message.MessageChain(
        [
            platform_message.Plain(text='Hello '),
            platform_message.Plain(text='world'),
            platform_message.At(target='16505551234', display='Alice'),
            platform_message.AtAll(),
            platform_message.Face(face_id=1, face_name='smile'),
            platform_message.Unknown(text='[note]'),
        ]
    )

    messages = await WhatsAppMessageConverter.yiri2target(chain)

    assert [item.type for item in messages] == ['text']
    assert messages[0].body == {'body': 'Hello world@Alice@All[smile][note]'}


async def test_outbound_forward_nodes_are_expanded():
    node = platform_message.ForwardMessageNode(
        sender_id='16505551234',
        sender_name='Alice',
        message_chain=platform_message.MessageChain([platform_message.Plain(text='inner')]),
    )
    chain = platform_message.MessageChain([platform_message.Forward(node_list=[node])])

    messages = await WhatsAppMessageConverter.yiri2target(chain)

    assert [item.body for item in messages] == [{'body': 'inner'}]


async def test_outbound_media_over_the_meta_limit_is_rejected():
    oversized = b'x' * (5 * 1024 * 1024 + 1)
    chain = platform_message.MessageChain(
        [platform_message.Image(base64=f'data:image/png;base64,{base64.b64encode(oversized).decode()}')]
    )

    with pytest.raises(ValueError, match='limited to'):
        await WhatsAppMessageConverter.yiri2target(chain)


async def test_reply_message_without_a_quote_has_no_context():
    client = DummyClient()
    adapter = build_adapter(client)
    event = await WhatsAppEventConverter().target2yiri(message())

    await adapter.reply_message(event, platform_message.MessageChain([platform_message.Plain(text='pong')]))

    assert 'context' not in client.sent[0]


async def test_reply_message_to_a_group_uses_the_group_target():
    client = DummyClient()
    adapter = build_adapter(client)
    event = await WhatsAppEventConverter().target2yiri(message(group_id='group-1'))

    await adapter.reply_message(event, platform_message.MessageChain([platform_message.Plain(text='pong')]))

    assert client.sent[0]['recipient_type'] == 'group'
    assert client.sent[0]['to'] == 'group-1'


# ---- Safety regression tests (#3696) ----


@pytest.mark.parametrize(
    'payload',
    [
        [],
        {'object': 'whatsapp_business_account', 'entry': 'not-a-list'},
        {'object': 'whatsapp_business_account', 'entry': [None, 42, {'changes': 'not-a-list'}]},
        {
            'object': 'whatsapp_business_account',
            'entry': [{'id': WABA_ID, 'changes': [None, {'field': 'messages', 'value': 'not-a-dict'}]}],
        },
        {
            'object': 'whatsapp_business_account',
            'entry': [{'id': WABA_ID, 'changes': [{'field': 'messages', 'value': {'metadata': 'not-a-dict'}}]}],
        },
        {
            'object': 'whatsapp_business_account',
            'entry': [
                {
                    'id': WABA_ID,
                    'changes': [
                        {
                            'field': 'messages',
                            'value': {
                                'messaging_product': 'whatsapp',
                                'metadata': {'phone_number_id': PHONE_NUMBER_ID},
                                'messages': 'not-a-list',
                                'statuses': 'not-a-list',
                            },
                        }
                    ],
                }
            ],
        },
        {
            'object': 'whatsapp_business_account',
            'entry': [
                {
                    'id': WABA_ID,
                    'changes': [
                        {
                            'field': 'messages',
                            'value': {
                                'messaging_product': 'whatsapp',
                                'metadata': {'phone_number_id': PHONE_NUMBER_ID},
                                'messages': [None, 'bad-item', 123],
                                'statuses': [None, 'bad-status'],
                            },
                        }
                    ],
                }
            ],
        },
    ],
)
async def test_webhook_ignores_malformed_nested_shapes_without_crash_or_dispatch(payload):
    adapter = build_adapter()
    sink = EventSink()
    adapter.register_listener(platform_events.EBAEvent, sink)
    body = json.dumps(payload).encode()

    response = await dispatch(adapter, body)

    assert response.status_code == 200
    assert sink.events == []


async def test_webhook_does_not_dispatch_statuses_errors_or_unknown_types_as_user_messages():
    logger = DummyLogger()
    adapter = build_adapter(logger=logger)
    user_messages = EventSink()
    legacy_friend = EventSink()
    legacy_group = EventSink()
    platform_specific = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, user_messages)
    adapter.register_listener(platform_events.FriendMessage, legacy_friend)
    adapter.register_listener(platform_events.GroupMessage, legacy_group)
    adapter.register_listener(platform_events.PlatformSpecificEvent, platform_specific)

    val = value(
        messages=[
            message(id='wamid.unk', type='unknown', text=None),
            message(id='wamid.unsup', type='unsupported', text=None),
            message(id='wamid.err', type='errors', text=None),
        ],
        statuses=[
            {
                'id': 'wamid.st1',
                'status': 'failed',
                'recipient_id': '16505551234',
                'errors': [{'code': 131026, 'title': 'Message undeliverable'}],
            }
        ],
    )
    val['errors'] = [{'code': 100, 'title': 'Invalid parameter'}]
    body = webhook_body(val)

    response = await dispatch(adapter, body)

    assert response.status_code == 200
    assert user_messages.events == []
    assert legacy_friend.events == []
    assert legacy_group.events == []
    assert [e.action for e in platform_specific.events] == [
        'whatsapp.unknown',
        'whatsapp.unsupported',
        'whatsapp.errors',
        'whatsapp.status',
    ]
    assert any(level == 'warning' and 'reported errors' in text for level, text in logger.lines)


async def test_webhook_drops_replayed_status_and_handles_malformed_interactive():
    adapter = build_adapter()
    user_messages = EventSink()
    callbacks = EventSink()
    platform_specific = EventSink()
    adapter.register_listener(platform_events.MessageReceivedEvent, user_messages)
    adapter.register_listener(platform_events.InteractionCallbackEvent, callbacks)
    adapter.register_listener(platform_events.PlatformSpecificEvent, platform_specific)

    status_body = webhook_body(
        value(statuses=[{'id': 'wamid.st-replay', 'status': 'sent', 'recipient_id': '16505551234'}])
    )
    assert (await dispatch(adapter, status_body)).status_code == 200
    assert (await dispatch(adapter, status_body)).status_code == 200
    assert len(platform_specific.events) == 1

    malformed_interactive = webhook_body(
        value(
            messages=[
                message(id='wamid.int1', type='interactive', text=None, interactive='not-a-dict'),
                message(id='wamid.int2', type='interactive', text=None, interactive={'button_reply': None}),
                message(
                    id='wamid.int3',
                    type='interactive',
                    text=None,
                    interactive={'button_reply': {'id': 'tampered-id', 'title': ''}},
                ),
            ]
        )
    )
    assert (await dispatch(adapter, malformed_interactive)).status_code == 200
    assert [e.message_id for e in user_messages.events] == ['wamid.int3']
    assert callbacks.events == []
    assert len(platform_specific.events) == 3


async def test_webhook_logs_do_not_leak_tokens_or_app_secret():
    logger = DummyLogger()
    adapter = build_adapter(logger=logger)

    bad_sig_body = webhook_body(value(messages=[message(id='wamid.sec1')]))
    await adapter.handle_unified_webhook('bot', '', DummyRequest(bad_sig_body, 'sha256=bad'))
    await adapter.handle_unified_webhook(
        'bot',
        '',
        DummyRequest(b'', None, method='GET', args={'hub.mode': 'subscribe', 'hub.verify_token': 'wrong', 'hub.challenge': '1'}),
    )

    combined_logs = '\n'.join(text for _, text in logger.lines)
    for secret in (ACCESS_TOKEN, VERIFY_TOKEN, APP_SECRET):
        assert secret not in combined_logs
