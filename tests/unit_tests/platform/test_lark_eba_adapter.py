from __future__ import annotations

import datetime
import hashlib
import json
import pathlib
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import yaml
from lark_oapi.api.im.v1 import Message
from lark_oapi.ws.exception import ClientException
from sqlalchemy.exc import TimeoutError as PoolTimeout

from langbot.pkg.platform.adapters.lark.adapter import LarkAdapter
from langbot.pkg.platform.sources.lark import LarkAdapter as LegacyLarkAdapter
from langbot.pkg.entity.errors.platform import AdapterConfigurationError
from langbot.pkg.platform.adapters.lark.event_converter import LarkEventConverter
from langbot.pkg.platform.adapters.lark.message_converter import LarkMessageConverter
from langbot.pkg.platform.adapters.lark.platform_api import PLATFORM_API_MAP
from langbot.pkg.platform.adapters.lark.interaction import (
    build_interaction_card,
    interaction_delivery_capabilities,
    interaction_event_from_callback,
)
from langbot.pkg.agent.runner.reply_stream import ReplyStreamRequest, ReplyStreamSession
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.runner.interaction import (
    InteractionHandle,
    InteractionRequest,
    InteractionSubmission,
)


async def _send_interaction(adapter, params):
    target = params['reply_target']
    request = InteractionRequest.model_validate(
        {
            'interaction_id': 'test-interaction',
            'title': 'Interaction',
            **params['request'],
        }
    )
    handle = await adapter.send_interaction(
        target['target_type'],
        target['target_id'],
        request,
        params['callback_token'],
        reply_to=target.get('message_id'),
    )
    return handle.model_dump()


async def _update_interaction(adapter, params):
    handle = InteractionHandle.model_validate(
        {
            **params['update_target'],
            'context': {'request': params['request']},
        }
    )
    submission = InteractionSubmission.model_validate(
        {
            'interaction_id': 'test-interaction',
            **params['submission'],
        }
    )
    return (await adapter.update_interaction(handle, params.get('state', 'submitted'), submission)).model_dump()


class DummyLogger(AbstractEventLogger):
    async def info(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def debug(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def warning(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def error(self, text, images=None, message_session_id=None, no_throw=True):
        pass


class DummyResponse:
    def __init__(self, data=None, ok=True):
        self.data = data or SimpleNamespace(message_id='reply-msg')
        self.code = 0 if ok else 1
        self.msg = 'ok' if ok else 'failed'
        self.raw = SimpleNamespace(content='{}', headers={'content-type': 'text/plain'})
        self.file = SimpleNamespace(read=lambda: b'data')
        self._ok = ok

    def success(self):
        return self._ok

    def get_log_id(self):
        return 'log-id'


def message_item(message_id='msg-remote'):
    return SimpleNamespace(
        message_id=message_id,
        msg_type='text',
        create_time=1_714_000_000_000,
        body=SimpleNamespace(content='{"text":"remote"}'),
        mentions=[],
        chat_id='chat-1',
    )


class DummyAPIClient:
    def __init__(self):
        self.im = SimpleNamespace(
            v1=SimpleNamespace(
                message=SimpleNamespace(
                    acreate=AsyncMock(return_value=DummyResponse()),
                    areply=AsyncMock(return_value=DummyResponse()),
                    aupdate=AsyncMock(return_value=DummyResponse()),
                    aget=AsyncMock(return_value=DummyResponse(SimpleNamespace(items=[]))),
                ),
                chat=SimpleNamespace(
                    aget=AsyncMock(return_value=DummyResponse(SimpleNamespace(chat_id='chat-1', name='LangBot Team')))
                ),
                image=SimpleNamespace(
                    acreate=AsyncMock(return_value=DummyResponse(SimpleNamespace(image_key='img-key')))
                ),
                file=SimpleNamespace(
                    acreate=AsyncMock(return_value=DummyResponse(SimpleNamespace(file_key='file-key')))
                ),
                message_resource=SimpleNamespace(aget=AsyncMock(return_value=DummyResponse())),
            )
        )
        self.auth = SimpleNamespace(
            v3=SimpleNamespace(
                app_ticket=SimpleNamespace(resend=AsyncMock(return_value=DummyResponse())),
                app_access_token=SimpleNamespace(create=AsyncMock(return_value=DummyResponse())),
                tenant_access_token=SimpleNamespace(create=AsyncMock(return_value=DummyResponse())),
            )
        )
        self.cardkit = SimpleNamespace(
            v1=SimpleNamespace(
                card=SimpleNamespace(
                    create=MagicMock(return_value=DummyResponse(SimpleNamespace(card_id='card-id'))),
                    acreate=AsyncMock(return_value=DummyResponse(SimpleNamespace(card_id='card-id'))),
                    aupdate=AsyncMock(return_value=DummyResponse()),
                ),
                card_element=SimpleNamespace(acontent=AsyncMock(return_value=DummyResponse())),
            )
        )


class DummyWSClient:
    def __init__(self):
        self._auto_reconnect = True
        self._connect = AsyncMock()
        self._disconnect = AsyncMock()
        self._reconnect = AsyncMock()


class DummyExpiringCache:
    def __init__(self, clear_interval=60):
        self.clear_interval = clear_interval

    def get(self, key):
        return None

    def set(self, key, value, ttl):
        return None


def manifest() -> dict:
    path = (
        pathlib.Path(__file__).parents[3]
        / 'src'
        / 'langbot'
        / 'pkg'
        / 'platform'
        / 'adapters'
        / 'lark'
        / 'manifest.yaml'
    )
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def make_adapter(config: dict | None = None) -> LarkAdapter:
    with patch('lark_oapi.ws.client.ExpiringCache', DummyExpiringCache):
        adapter = LarkAdapter(
            {
                'app_id': 'cli_xxx',
                'app_secret': 'secret',
                'bot_name': 'LangBotDev',
                'enable-webhook': False,
                'enable-stream-reply': False,
                'app_type': 'self',
                **(config or {}),
            },
            DummyLogger(),
        )
    adapter.message_converter = LarkMessageConverter()
    adapter.api_client = DummyAPIClient()
    adapter.bot = DummyWSClient()
    return adapter


def signed_webhook_request(payload: dict, encrypt_key: str) -> SimpleNamespace:
    """Build a Quart-request-like double carrying a valid X-Lark-Signature.

    Mirrors Lark's documented event-security-verification scheme:
    sha256(timestamp + nonce + encrypt_key + body).
    """
    body = json.dumps(payload).encode('utf-8')
    timestamp = '1714000000'
    nonce = 'nonce-1'
    signature = hashlib.sha256((timestamp + nonce + encrypt_key).encode('utf-8') + body).hexdigest()
    return SimpleNamespace(
        get_data=lambda: asyncio.sleep(0, result=body),
        headers={
            'X-Lark-Request-Timestamp': timestamp,
            'X-Lark-Request-Nonce': nonce,
            'X-Lark-Signature': signature,
        },
    )


def lark_event(chat_type='group', message_type='text', content=None):
    message = SimpleNamespace(
        message_id='msg-1',
        message_type=message_type,
        content=content or '{"text":"hello @_user_1"}',
        create_time=1_714_000_000_000,
        mentions=[SimpleNamespace(key='@_user_1', id='user-mention', name='Alice')],
        chat_type=chat_type,
        chat_id='chat-1',
        parent_id=None,
        thread_id=None,
    )
    sender = SimpleNamespace(sender_id=SimpleNamespace(open_id='user-1', union_id='Alice Union'))
    header = SimpleNamespace(tenant_key='tenant-1')
    return SimpleNamespace(event=SimpleNamespace(message=message, sender=sender), header=header, schema='2.0')


def test_lark_supported_events_match_manifest():
    assert make_adapter().get_supported_events() == manifest()['spec']['supported_events']


def test_lark_supported_apis_match_manifest():
    supported_apis = make_adapter().get_supported_apis()
    manifest_apis = manifest()['spec']['supported_apis']

    assert supported_apis == manifest_apis['required'] + manifest_apis['optional']


def test_lark_platform_api_map_matches_manifest():
    manifest_actions = {item['action'] for item in manifest()['spec']['platform_specific_apis']}

    assert set(PLATFORM_API_MAP) == manifest_actions


@pytest.mark.asyncio
async def test_lark_kill_cancels_sdk_cache_task():
    adapter = make_adapter()
    cache_task = asyncio.create_task(asyncio.sleep(60))
    adapter.bot._cache = SimpleNamespace(_cron=cache_task)

    assert await adapter.kill() is True
    assert cache_task.cancelled()
    adapter.bot._disconnect.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_lark_message_converter_maps_outbound_components():
    with (
        patch.object(LarkMessageConverter, 'upload_image_to_lark', AsyncMock(return_value='img-key')),
        patch.object(LarkMessageConverter, 'upload_file_to_lark', AsyncMock(return_value='file-key')),
        patch.object(LarkMessageConverter, '_get_component_bytes', AsyncMock(return_value=b'data')),
    ):
        text_elements, media_items = await LarkMessageConverter.yiri2target(
            platform_message.MessageChain(
                [
                    platform_message.Plain(text='hello\n\nsecond'),
                    platform_message.At(target='ou_user', display='Alice'),
                    platform_message.AtAll(),
                    platform_message.Image(base64='ZGF0YQ=='),
                    platform_message.Voice(base64='ZGF0YQ==', length=2),
                    platform_message.File(name='doc.txt', base64='ZGF0YQ=='),
                    platform_message.Quote(
                        id='origin', origin=platform_message.MessageChain([platform_message.Plain(text='quoted')])
                    ),
                    platform_message.Forward(
                        node_list=[
                            platform_message.ForwardMessageNode(
                                sender_id='user-2',
                                sender_name='Bob',
                                message_chain=platform_message.MessageChain([platform_message.Plain(text='node')]),
                            )
                        ]
                    ),
                ]
            ),
            DummyAPIClient(),
        )

    assert any(ele.get('text') == 'hello' for paragraph in text_elements for ele in paragraph)
    assert any(ele.get('user_id') == 'ou_user' for paragraph in text_elements for ele in paragraph)
    assert any(ele.get('user_id') == 'all' for paragraph in text_elements for ele in paragraph)
    assert {'msg_type': 'image', 'content': {'image_key': 'img-key'}} in media_items
    assert {'msg_type': 'audio', 'content': {'file_key': 'file-key'}} in media_items
    assert {'msg_type': 'file', 'content': {'file_key': 'file-key'}} in media_items


@pytest.mark.asyncio
async def test_lark_message_converter_keeps_quote_and_forward_order():
    def chain(text):
        return platform_message.MessageChain([platform_message.Plain(text=text)])

    text_elements, _ = await LarkMessageConverter.yiri2target(
        platform_message.MessageChain(
            [
                platform_message.Plain(text='before'),
                platform_message.Quote(id='om_1', origin=chain('quoted')),
                platform_message.Plain(text='between'),
                platform_message.Forward(
                    node_list=[
                        platform_message.ForwardMessageNode(sender_name='Alice', message_chain=chain('from alice')),
                        platform_message.ForwardMessageNode(sender_name='Bob', message_chain=chain('from bob')),
                    ]
                ),
                platform_message.Plain(text='after'),
            ]
        ),
        DummyAPIClient(),
    )

    texts = [ele['text'].strip() for paragraph in text_elements for ele in paragraph]
    assert texts == [
        'before',
        '[引用消息 om_1]',
        'quoted',
        'between',
        '[Alice]',
        'from alice',
        '[Bob]',
        'from bob',
        'after',
    ]


@pytest.mark.asyncio
async def test_lark_message_converter_maps_inbound_components():
    with patch.object(
        LarkMessageConverter,
        '_download_resource',
        AsyncMock(
            return_value={
                'url': 'file:///tmp/file',
                'path': '/tmp/file',
                'base64': 'data:text/plain;base64,ZGF0YQ==',
                'size': 4,
            }
        ),
    ):
        text_chain = await LarkMessageConverter.target2yiri(lark_event().event.message, DummyAPIClient())
        image_chain = await LarkMessageConverter.target2yiri(
            lark_event(message_type='image', content='{"image_key":"img-key"}').event.message, DummyAPIClient()
        )
        file_chain = await LarkMessageConverter.target2yiri(
            lark_event(message_type='file', content='{"file_key":"file-key","file_name":"doc.txt"}').event.message,
            DummyAPIClient(),
        )

    assert isinstance(text_chain[0], platform_message.Source)
    assert isinstance(text_chain[1], platform_message.Plain)
    assert isinstance(text_chain[2], platform_message.At)
    assert text_chain[2].target == 'user-mention'
    assert isinstance(image_chain[1], platform_message.Image)
    assert image_chain[1].image_id == 'img-key'
    assert isinstance(file_chain[1], platform_message.File)
    assert file_chain[1].name == 'doc.txt'


@pytest.mark.asyncio
async def test_lark_text_message_maps_mention_all_placeholder():
    chain = await LarkMessageConverter.target2yiri(
        lark_event(content='{"text":"@_all 请看公告"}').event.message, DummyAPIClient()
    )

    assert any(isinstance(part, platform_message.AtAll) for part in chain)
    assert not any(isinstance(part, platform_message.Plain) and '@_all' in part.text for part in chain)


@pytest.mark.asyncio
async def test_lark_text_mention_all_requires_token_boundary():
    chain = await LarkMessageConverter.target2yiri(
        lark_event(content='{"text":"@_all_employees ping"}').event.message, DummyAPIClient()
    )

    assert not any(isinstance(part, platform_message.AtAll) for part in chain)
    text = ''.join(part.text for part in chain if isinstance(part, platform_message.Plain))
    assert '@_all_employees' in text


@pytest.mark.asyncio
async def test_lark_event_converter_maps_group_and_private_message():
    group_event = await LarkEventConverter.target2yiri(lark_event('group'), DummyAPIClient())

    assert isinstance(group_event, platform_events.MessageReceivedEvent)
    assert group_event.adapter_name == 'lark-omni'
    assert group_event.chat_type == platform_entities.ChatType.GROUP
    assert group_event.chat_id == 'chat-1'
    assert group_event.group.id == 'chat-1'
    assert group_event.sender.id == 'user-1'

    private_event = await LarkEventConverter.target2yiri(
        lark_event('p2p', content='{"text":"hello"}'),
        DummyAPIClient(),
    )
    assert private_event.chat_type == platform_entities.ChatType.PRIVATE
    assert private_event.chat_id == 'user-1'
    assert private_event.group is None


@pytest.mark.asyncio
@pytest.mark.parametrize('chat_type', ['p2p', 'group'])
@pytest.mark.parametrize('thread_id', [None, '', 'omt_1'])
async def test_lark_converter_preserves_explicit_thread_only(chat_type, thread_id):
    raw = lark_event(chat_type, content='{"text":"hello"}')
    raw.event.message.root_id = 'om_root'
    raw.event.message.thread_id = thread_id
    event = await LarkEventConverter.target2yiri(raw, DummyAPIClient())
    assert event.thread_id == (thread_id or None)
    assert event.chat_id == ('user-1' if chat_type == 'p2p' else 'chat-1')


@pytest.mark.asyncio
async def test_lark_adapter_dispatches_and_caches_message_event():
    adapter = make_adapter()
    adapter._get_bot_open_id = AsyncMock(return_value='bot-open-id')
    calls: list[platform_events.Event] = []

    async def listener(event, adapter):
        calls.append(event)

    adapter.register_listener(platform_events.MessageReceivedEvent, listener)
    await adapter._handle_message_event(lark_event())

    assert len(calls) == 1
    received = calls[0]
    assert isinstance(received, platform_events.MessageReceivedEvent)
    assert await adapter.get_message('group', 'chat-1', 'msg-1') == received
    assert (await adapter.get_group_info('chat-1')).name == ''
    assert (await adapter.get_user_info('user-1')).nickname == 'Alice Union'


@pytest.mark.asyncio
async def test_lark_get_message_fetches_uncached_message():
    adapter = make_adapter()
    adapter.api_client.im.v1.message.aget = AsyncMock(
        return_value=DummyResponse(SimpleNamespace(items=[message_item('msg-remote')]))
    )

    event = await adapter.get_message('group', 'chat-1', 'msg-remote')

    assert event.adapter_name == 'lark-omni'
    assert event.message_id == 'msg-remote'
    assert event.chat_type == platform_entities.ChatType.GROUP
    assert isinstance(event.message_chain[1], platform_message.Plain)
    assert event.message_chain[1].text == 'remote'


@pytest.mark.asyncio
@pytest.mark.parametrize('id_type', ['open_id', 'user_id', None])
async def test_lark_fetched_message_preserves_sdk_mentions(id_type):
    adapter = make_adapter()
    item = Message(
        {
            'message_id': 'msg-remote',
            'msg_type': 'text',
            'create_time': 1_714_000_000_000,
            'chat_id': 'chat-1',
            'body': {'content': '{"text":"hello @_user_1"}'},
            'mentions': [{'key': '@_user_1', 'id': 'ou_alice', 'id_type': id_type, 'name': 'Alice'}],
        }
    )
    adapter.api_client.im.v1.message.aget = AsyncMock(return_value=DummyResponse(SimpleNamespace(items=[item])))

    quote = await LarkEventConverter._fetch_quoted_message('msg-remote', adapter.api_client)
    event = await adapter.get_message('group', 'chat-1', 'msg-remote')

    for chain in (quote, event.message_chain):
        mentions = [part for part in chain if isinstance(part, platform_message.At)]
        assert len(mentions) == 1
        assert mentions[0].target == 'ou_alice'
        assert mentions[0].display == 'Alice'


@pytest.mark.asyncio
async def test_lark_send_reply_platform_api_and_modes():
    adapter = make_adapter()
    message = platform_message.MessageChain([platform_message.Plain(text='hello')])

    sent = await adapter.send_message('group', 'chat-1', message)
    assert sent.raw['message_ids'] == ['reply-msg']
    adapter.api_client.im.v1.message.acreate.assert_awaited_once()

    source_event = await LarkEventConverter.target2yiri(lark_event(), adapter.api_client)
    replied = await adapter.reply_message(source_event, message)
    assert replied.raw['message_ids'] == ['reply-msg']
    adapter.api_client.im.v1.message.areply.assert_awaited_once()

    assert await adapter.call_platform_api('check_tenant_access_token', {}) == {'ok': True}

    await adapter.run_async()
    adapter.bot._connect.assert_awaited_once()

    webhook_adapter = make_adapter({'enable-webhook': True})
    task = asyncio.create_task(webhook_adapter.run_async())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    webhook_adapter.bot._connect.assert_not_awaited()


@pytest.mark.parametrize('adapter_class', [LarkAdapter, LegacyLarkAdapter])
async def test_lark_connect_is_independent_of_workspace_language(adapter_class):
    adapter = make_adapter()
    adapter.logger.ap = SimpleNamespace()
    adapter.logger.execution_context = SimpleNamespace(workspace_uuid='workspace-a')
    with patch('langbot.pkg.i18n.adapters.get_workspace_language', side_effect=PoolTimeout('pool exhausted')) as lookup:
        await adapter_class.run_async(adapter)
        lookup.assert_not_called()
    adapter.bot._connect.side_effect = ClientException(1, 'invalid app secret')
    with pytest.raises(AdapterConfigurationError):
        await adapter_class.run_async(adapter)


def test_lark_interaction_card_uses_host_callback_token_and_indexes():
    card = build_interaction_card(
        {
            'title': 'Approve?',
            'actions': [{'id': 'approve', 'label': 'Approve', 'style': 'primary'}],
        },
        'callback-token',
        {'target_type': 'group', 'target_id': 'chat-1'},
    )

    assert card['schema'] == '2.0'
    button = card['body']['elements'][-1]['columns'][0]['elements'][0]
    assert button['behaviors'][0]['value'] == {'lbi': 'callback-token', 't': 'group', 'ck': 1, 'a': 0}


def test_lark_interaction_card_uses_native_text_input_form():
    card = build_interaction_card(
        {
            'title': 'Add context',
            'fields': [
                {
                    'id': 'comment',
                    'label': 'Comment',
                    'type': 'textarea',
                    'required': True,
                    'placeholder': 'Explain the decision',
                }
            ],
            'actions': [],
        },
        'callback-token',
        {'target_type': 'group', 'target_id': 'chat-1'},
    )

    form = next(element for element in card['body']['elements'] if element['tag'] == 'form')
    field, submit = form['elements']
    assert field['tag'] == 'input'
    assert field['input_type'] == 'multiline_text'
    assert field['required'] is True
    assert submit['form_action_type'] == 'submit'
    assert submit['behaviors'][0]['value'] == {
        'lbi': 'callback-token',
        't': 'group',
        'ck': 1,
        'fm': {'lbi_field_0': 'comment'},
        'ft': {'comment': 'textarea'},
    }


def test_lark_interaction_card_uses_native_select_and_declares_fields():
    card = build_interaction_card(
        {
            'title': 'Priority',
            'fields': [
                {
                    'id': 'priority',
                    'label': 'Priority',
                    'type': 'select',
                    'required': True,
                    'options': [
                        {'value': 'normal', 'label': 'Normal'},
                        {'value': 'urgent', 'label': 'Urgent'},
                    ],
                }
            ],
            'actions': [],
        },
        'callback-token',
        {'target_type': 'person', 'target_id': 'user-1'},
    )

    form = next(element for element in card['body']['elements'] if element['tag'] == 'form')
    label, select, submit = form['elements']
    assert label == {'tag': 'markdown', 'content': '**Priority***'}
    assert select['tag'] == 'select_static'
    assert [option['value'] for option in select['options']] == ['normal', 'urgent']
    assert submit['form_action_type'] == 'submit'
    assert interaction_delivery_capabilities()['field_types'] == ['text', 'textarea', 'number', 'select']
    assert interaction_delivery_capabilities()['supports_updates'] is True


@pytest.mark.asyncio
async def test_lark_interaction_request_sends_interactive_message():
    adapter = make_adapter()

    result = await _send_interaction(
        adapter,
        {
            'callback_token': 'callback-token',
            'reply_target': {'target_type': 'person', 'target_id': 'user-1'},
            'request': {
                'interaction_id': 'form-1',
                'title': 'Approve?',
                'actions': [{'id': 'approve', 'label': 'Approve'}],
                'fallback_text': 'Reply approve.',
            },
        },
    )

    assert result['rich'] is True
    assert result['card_id'] == 'card-id'
    adapter.api_client.cardkit.v1.card.acreate.assert_awaited_once()
    request = adapter.api_client.im.v1.message.acreate.await_args.args[0]
    assert request.receive_id_type == 'open_id'
    assert request.request_body.msg_type == 'interactive'
    assert json.loads(request.request_body.content) == {'type': 'card', 'data': {'card_id': 'card-id'}}


@pytest.mark.asyncio
async def test_lark_expired_interaction_updates_existing_card():
    adapter = make_adapter()

    result = await _update_interaction(
        adapter,
        {
            'state': 'expired',
            'update_target': {'message_id': 'card-message-1', 'card_id': 'card-id', 'sequence': 0, 'rich': True},
            'request': {'title': 'Choose action', 'actions': [{'id': 'approve', 'label': 'Approve'}]},
            'submission': {},
        },
    )

    assert result['message_id'] == 'card-message-1'
    assert result['sequence'] == 1
    adapter.api_client.im.v1.message.acreate.assert_not_awaited()
    update_request = adapter.api_client.cardkit.v1.card.aupdate.await_args.args[0]
    assert update_request.card_id == 'card-id'
    assert update_request.request_body.sequence == 1
    card = json.loads(update_request.request_body.card.data)
    assert card['header']['title']['content'] == 'Choose action'
    assert 'Expired' in card['body']['elements'][-1]['content']


@pytest.mark.asyncio
async def test_lark_interaction_acknowledge_replaces_controls_with_summary():
    adapter = make_adapter()

    result = await _update_interaction(
        adapter,
        {
            'update_target': {
                'message_id': 'card-message-1',
                'card_id': 'card-id',
                'sequence': 0,
                'rich': True,
            },
            'request': {
                'title': 'Manual review',
                'fields': [{'id': 'comment', 'label': 'Comment'}],
            },
            'submission': {'values': {'comment': 'Looks good'}},
        },
    )

    assert result['updated'] is True
    update_request = adapter.api_client.cardkit.v1.card.aupdate.await_args.args[0]
    card = json.loads(update_request.request_body.card.data)
    content = card['body']['elements'][-1]['content']
    assert content == '✅ Comment：Looks good'


@pytest.mark.asyncio
async def test_lark_interaction_update_keeps_prior_values():
    adapter = make_adapter()
    update_target = {
        'message_id': 'card-message-1',
        'card_id': 'card-id',
        'sequence': 1,
        'rich': True,
        'submitted_values': [{'label': 'Question', 'value': '123'}],
    }

    final_result = await _update_interaction(
        adapter,
        {
            'update_target': update_target,
            'request': {
                'title': 'Manual review',
                'actions': [{'id': 'or', 'label': 'or'}],
            },
            'submission': {'action_id': 'or', 'values': {}},
        },
    )

    final_update = adapter.api_client.cardkit.v1.card.aupdate.await_args.args[0]
    final_card = json.loads(final_update.request_body.card.data)
    final_content = final_card['body']['elements'][-1]['content']
    assert '✅ Action：or' in final_content
    assert '✅ Question：123' in final_card['body']['elements'][0]['content']
    assert final_result['submitted_values'] == [
        {'label': 'Question', 'value': '123'},
        {'label': 'Action', 'value': 'or'},
    ]


def test_lark_dify_layout_keeps_prompts_next_to_submitted_values():
    prior_values = [
        {
            'description': '11\n请输入你的问题',
            'label': 'us_input',
            'value': '回复我你好',
        }
    ]
    select_card = build_interaction_card(
        {
            'title': '人工介入',
            'description': '请选择你的答案',
            'fields': [
                {
                    'id': 'field_2',
                    'label': 'xiala',
                    'type': 'select',
                    'options': [
                        {'value': '1', 'label': '1'},
                        {'value': '2', 'label': '2'},
                    ],
                }
            ],
            'actions': [],
        },
        'callback-token',
        {'target_type': 'person', 'target_id': 'user-1'},
        prior_values,
    )

    select_elements = select_card['body']['elements']
    assert select_elements[0]['content'] == '11\n请输入你的问题\n✅ us_input：回复我你好'
    assert select_elements[1]['content'] == '请选择你的答案'
    assert select_elements[2]['tag'] == 'form'

    action_card = build_interaction_card(
        {
            'title': '人工介入',
            'description': None,
            'fields': [],
            'actions': [{'id': 'action_1', 'label': 'or'}],
        },
        'callback-token',
        {'target_type': 'person', 'target_id': 'user-1'},
        [
            *prior_values,
            {
                'description': '请选择你的答案',
                'label': 'xiala',
                'value': '1',
            },
        ],
    )

    action_elements = action_card['body']['elements']
    assert [element['content'] for element in action_elements[:2]] == [
        '11\n请输入你的问题\n✅ us_input：回复我你好',
        '请选择你的答案\n✅ xiala：1',
    ]
    assert action_elements[2]['columns'][0]['elements'][0]['text']['content'] == 'or'


def test_lark_message_id_from_card_callback_source():
    adapter = make_adapter()
    callback_source = SimpleNamespace(
        event=SimpleNamespace(context=SimpleNamespace(open_message_id='card-message-1')),
    )

    assert (
        adapter._message_id_from_source(SimpleNamespace(message_id=None, source_platform_object=callback_source))
        == 'card-message-1'
    )
    assert (
        adapter._message_id_from_source(
            SimpleNamespace(
                message_id=None,
                source_platform_object={'event': {'context': {'open_message_id': 'webhook-message-1'}}},
            )
        )
        == 'webhook-message-1'
    )


@pytest.mark.asyncio
async def test_lark_streaming_card_uses_strictly_increasing_sequences():
    adapter = make_adapter()
    adapter.card_id_dict['response-1'] = 'stream-card-1'
    adapter.card_sequence_dict['stream-card-1'] = 0
    adapter.message_converter.yiri2target = AsyncMock(return_value=([[{'tag': 'text', 'text': 'answer'}]], []))
    bot_message = SimpleNamespace(resp_message_id='response-1', msg_sequence=1, tool_calls=None)
    source = SimpleNamespace(source_platform_object=None)
    message = platform_message.MessageChain([platform_message.Plain(text='answer')])

    await adapter.reply_message_chunk(source, bot_message, message)
    first_request = adapter.api_client.cardkit.v1.card_element.acontent.call_args.args[0]
    assert first_request.request_body.sequence == 1

    bot_message.msg_sequence = 2
    await adapter.reply_message_chunk(source, bot_message, message)
    assert adapter.api_client.cardkit.v1.card_element.acontent.call_count == 1

    bot_message.msg_sequence = 8
    await adapter.reply_message_chunk(source, bot_message, message)
    second_request = adapter.api_client.cardkit.v1.card_element.acontent.call_args.args[0]
    assert second_request.request_body.sequence == 2

    bot_message.msg_sequence = 9
    await adapter.reply_message_chunk(source, bot_message, message, is_final=True)
    final_request = adapter.api_client.cardkit.v1.card.aupdate.call_args.args[0]
    assert final_request.request_body.sequence == 3
    final_card = json.loads(final_request.request_body.card.data)
    assert final_card['body']['elements'][0] == {'tag': 'markdown', 'content': 'answer'}
    assert 'header' not in final_card
    assert (
        final_card['body']['elements'][-1]['columns'][1]['elements'][0]['content']
        == '[LangBot](https://langbot.app?utm_source=feishu&utm_medium=bot_card&utm_campaign=langbot)'
    )
    assert not final_card['config'].get('streaming_mode', False)
    assert 'response-1' not in adapter.card_id_dict
    assert 'stream-card-1' not in adapter.card_sequence_dict
    assert 'stream-card-1' not in adapter.card_last_update_dict


@pytest.mark.asyncio
async def test_lark_streaming_card_updates_sparse_chunks_without_waiting_for_eighth():
    adapter = make_adapter()
    adapter.card_id_dict['response-1'] = 'stream-card-1'
    adapter.card_sequence_dict['stream-card-1'] = 1
    adapter.card_last_update_dict['stream-card-1'] = time.monotonic() - 2
    adapter.message_converter.yiri2target = AsyncMock(return_value=([[{'tag': 'text', 'text': 'new progress'}]], []))
    bot_message = SimpleNamespace(resp_message_id='response-1', msg_sequence=2, tool_calls=None)
    source = SimpleNamespace(source_platform_object=None)
    message = platform_message.MessageChain([platform_message.Plain(text='new progress')])

    await adapter.reply_message_chunk(source, bot_message, message)

    request = adapter.api_client.cardkit.v1.card_element.acontent.call_args.args[0]
    assert request.request_body.sequence == 2


@pytest.mark.asyncio
async def test_lark_streaming_card_uses_cumulative_runner_content():
    adapter = make_adapter()
    adapter.card_id_dict['response-1'] = 'stream-card-1'
    adapter.card_sequence_dict['stream-card-1'] = 0
    adapter.message_converter.yiri2target = AsyncMock(
        return_value=([[{'tag': 'text', 'text': 'latest chunk only'}]], [])
    )
    bot_message = SimpleNamespace(
        resp_message_id='response-1',
        msg_sequence=2,
        all_content='first chunk\n\nlatest chunk only',
        tool_calls=None,
    )
    source = SimpleNamespace(source_platform_object=None)
    message = platform_message.MessageChain([platform_message.Plain(text='latest chunk only')])

    await adapter.reply_message_chunk(source, bot_message, message)

    request = adapter.api_client.cardkit.v1.card_element.acontent.call_args.args[0]
    assert request.request_body.content == 'first chunk\n\nlatest chunk only'
    adapter.message_converter.yiri2target.assert_not_awaited()


@pytest.mark.asyncio
async def test_lark_streaming_card_first_real_runner_chunk_uses_sequence_one():
    adapter = make_adapter()
    adapter.card_id_dict['response-1'] = 'stream-card-1'
    adapter.card_sequence_dict['stream-card-1'] = 0
    adapter.message_converter.yiri2target = AsyncMock(return_value=([[{'tag': 'text', 'text': 'answer'}]], []))
    bot_message = SimpleNamespace(resp_message_id='response-1', msg_sequence=1, tool_calls=None)
    source = SimpleNamespace(source_platform_object=None)
    message = platform_message.MessageChain([platform_message.Plain(text='answer')])

    await adapter.reply_message_chunk(source, bot_message, message, is_final=True)

    request = adapter.api_client.cardkit.v1.card.aupdate.call_args.args[0]
    assert request.request_body.sequence == 1


@pytest.mark.asyncio
async def test_lark_streaming_card_falls_back_to_full_card_update_when_stream_closes():
    adapter = make_adapter()
    adapter.card_id_dict['response-1'] = 'stream-card-1'
    adapter.card_sequence_dict['stream-card-1'] = 1
    adapter.card_last_update_dict['stream-card-1'] = time.monotonic() - 2
    closed_response = DummyResponse(ok=False)
    closed_response.code = 300309
    closed_response.msg = 'streaming mode is closed'
    adapter.api_client.cardkit.v1.card_element.acontent.return_value = closed_response
    adapter.message_converter.yiri2target = AsyncMock(
        return_value=([[{'tag': 'text', 'text': 'continued progress'}]], [])
    )
    bot_message = SimpleNamespace(resp_message_id='response-1', msg_sequence=2, tool_calls=None)
    source = SimpleNamespace(source_platform_object=None)
    message = platform_message.MessageChain([platform_message.Plain(text='continued progress')])

    await adapter.reply_message_chunk(source, bot_message, message)

    update_request = adapter.api_client.cardkit.v1.card.aupdate.await_args.args[0]
    updated_card = json.loads(update_request.request_body.card.data)
    assert update_request.request_body.sequence == 3
    assert updated_card['config'] == {'update_multi': True}
    assert updated_card['body']['elements'][0]['content'] == 'continued progress'
    assert 'stream-card-1' in adapter.closed_streaming_cards

    bot_message.msg_sequence = 3
    adapter.card_last_update_dict['stream-card-1'] = time.monotonic() - 2
    await adapter.reply_message_chunk(source, bot_message, message, is_final=True)

    assert adapter.api_client.cardkit.v1.card_element.acontent.call_count == 1
    assert adapter.api_client.cardkit.v1.card.aupdate.await_count == 2
    assert 'stream-card-1' not in adapter.closed_streaming_cards


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('target_type', 'target_id', 'receive_id_type'),
    [
        ('person', 'user-1', 'open_id'),
        ('group', 'chat-1', 'chat_id'),
    ],
)
async def test_lark_hitl_reply_stream_creates_and_updates_new_card(target_type, target_id, receive_id_type):
    adapter = make_adapter({'enable-stream-reply': True})
    event = SimpleNamespace(
        event_type='message.received',
        delivery=SimpleNamespace(
            surface='platform',
            platform_capabilities={},
            reply_target={'target_type': target_type, 'target_id': target_id, 'message_id': 'interaction-card'},
        ),
    )
    session = ReplyStreamSession(event, adapter)
    stream_id = uuid4()

    first = await session.apply(ReplyStreamRequest(stream_id=stream_id, operation='update', text='partial'))
    final = await session.apply(ReplyStreamRequest(stream_id=stream_id, operation='finish', text='complete'))

    assert first['delivery'] == final['delivery'] == 'streaming'
    request = adapter.api_client.im.v1.message.acreate.await_args.args[0]
    assert request.receive_id_type == receive_id_type
    assert request.request_body.receive_id == target_id
    assert request.request_body.msg_type == 'interactive'
    assert adapter.api_client.im.v1.message.areply.await_count == 0
    assert adapter.api_client.cardkit.v1.card_element.acontent.await_count == 1
    final_card = json.loads(adapter.api_client.cardkit.v1.card.aupdate.await_args.args[0].request_body.card.data)
    assert final_card['body']['elements'][0]['content'] == 'complete'
    assert not adapter.card_id_dict
    await session.close()


def test_lark_interaction_callback_builds_scoped_host_event():
    callback = SimpleNamespace(
        event=SimpleNamespace(
            action=SimpleNamespace(value={'lbi': 'callback-token', 't': 'group', 'a': 1}),
            operator=SimpleNamespace(open_id='user-1'),
            context=SimpleNamespace(open_chat_id='chat-1', open_message_id='card-message-1'),
        )
    )

    event = interaction_event_from_callback(callback)

    assert isinstance(event, platform_events.InteractionCallbackEvent)
    assert event.callback_token == 'callback-token'
    assert event.raw_submission['action_ref'] == 1
    assert event.actor_id == 'user-1'
    assert event.target_id == 'chat-1'
    assert event.callback_context['message_id'] == 'card-message-1'


def test_lark_native_form_callback_submits_typed_field_value():
    callback = SimpleNamespace(
        event=SimpleNamespace(
            action=SimpleNamespace(
                value={
                    'lbi': 'callback-token',
                    't': 'person',
                    'fm': {'lbi_field_0': 'score'},
                    'ft': {'score': 'number'},
                },
                form_value={'lbi_field_0': '42.5'},
            ),
            operator=SimpleNamespace(open_id='user-1'),
            context=SimpleNamespace(open_chat_id='chat-1'),
        )
    )

    event = interaction_event_from_callback(callback)

    assert event.callback_token == 'callback-token'
    assert event.target_type == 'person'
    assert event.target_id == 'user-1'
    assert event.values == {'score': 42.5}


@pytest.mark.asyncio
async def test_lark_webhook_dispatches_native_form_submission():
    adapter = make_adapter({'enable-webhook': True, 'encrypt-key': 'test-encrypt-key'})
    calls: list[platform_events.Event] = []

    async def listener(event, adapter):
        calls.append(event)

    adapter.register_listener(platform_events.InteractionCallbackEvent, listener)
    payload = {
        'schema': '2.0',
        'header': {'event_type': 'card.action.trigger'},
        'event': {
            'action': {
                'value': {
                    'lbi': 'callback-token',
                    't': 'group',
                    'fm': {'lbi_field_0': 'comment'},
                    'ft': {'comment': 'textarea'},
                },
                'form_value': {'lbi_field_0': 'Looks good'},
            },
            'operator': {'open_id': 'user-1'},
            'context': {'open_chat_id': 'chat-1', 'open_message_id': 'card-message-1'},
        },
    }
    request = signed_webhook_request(payload, 'test-encrypt-key')

    response = await adapter.handle_unified_webhook('bot-1', '', request)

    assert response['toast'] == {'type': 'success', 'content': 'Submitted'}
    assert response['card']['type'] == 'raw'
    assert response['card']['data']['elements'][0]['text']['content'] == '**Submitted**'
    assert len(calls) == 1
    assert isinstance(calls[0], platform_events.InteractionCallbackEvent)
    assert calls[0].callback_token == 'callback-token'
    assert calls[0].values == {'comment': 'Looks good'}
    assert calls[0].callback_context['message_id'] == 'card-message-1'


@pytest.mark.asyncio
async def test_lark_webhook_cardkit_submission_uses_async_card_update_only():
    adapter = make_adapter({'enable-webhook': True, 'encrypt-key': 'test-encrypt-key'})

    async def listener(event, adapter):
        pass

    adapter.register_listener(platform_events.InteractionCallbackEvent, listener)
    payload = {
        'schema': '2.0',
        'header': {'event_type': 'card.action.trigger'},
        'event': {
            'action': {'value': {'lbi': 'callback-token', 't': 'group', 'ck': 1, 'a': 0}},
            'operator': {'open_id': 'user-1'},
            'context': {'open_chat_id': 'chat-1', 'open_message_id': 'card-message-1'},
        },
    }
    request = signed_webhook_request(payload, 'test-encrypt-key')

    response = await adapter.handle_unified_webhook('bot-1', '', request)

    assert response == {'toast': {'type': 'success', 'content': 'Submitted'}}


@pytest.mark.asyncio
async def test_lark_webhook_rejects_unsigned_callback_with_no_encrypt_key():
    """A bot without either callback credential must reject inbound events.

    Spoofed message.received events must never reach a listener.
    """
    adapter = make_adapter({'enable-webhook': True})
    calls: list[platform_events.Event] = []

    async def listener(event, adapter):
        calls.append(event)

    adapter.register_listener(platform_events.PlatformSpecificEvent, listener)
    payload = {
        'schema': '2.0',
        'header': {'event_type': 'im.message.receive_v1'},
        'event': {
            'message': {'message_id': 'spoofed-msg', 'chat_id': 'chat-1', 'chat_type': 'p2p', 'content': '{}'},
            'sender': {'sender_id': {'open_id': 'attacker'}},
        },
    }
    request = SimpleNamespace(
        get_data=lambda: asyncio.sleep(0, result=json.dumps(payload).encode('utf-8')),
        headers={},
    )

    response, status = await adapter.handle_unified_webhook('bot-1', '', request)

    assert status == 403
    assert calls == []


@pytest.mark.asyncio
async def test_lark_webhook_rejects_wrong_signature():
    """A caller who knows the webhook URL but not the Encrypt Key must not
    be able to forge a valid X-Lark-Signature and inject a card action."""
    adapter = make_adapter({'enable-webhook': True, 'encrypt-key': 'real-encrypt-key'})
    payload = {
        'schema': '2.0',
        'header': {'event_type': 'card.action.trigger'},
        'event': {
            'action': {'value': {'lbi': 'callback-token', 't': 'group', 'ck': 1, 'a': 0}},
            'operator': {'open_id': 'user-1'},
            'context': {'open_chat_id': 'chat-1', 'open_message_id': 'card-message-1'},
        },
    }
    request = signed_webhook_request(payload, 'wrong-encrypt-key')

    response, status = await adapter.handle_unified_webhook('bot-1', '', request)

    assert status == 403


def test_lark_stream_card_separates_multiple_reasoning_rounds():
    from langbot.pkg.platform.adapters.lark.stream_card import build_card, streaming_text

    content = '<think>first thought</think>first answer<think>second thought</think>final answer'
    preview = streaming_text(content)
    assert '<think>' not in preview and '</think>' not in preview
    card = build_card(content)
    panel, answer, footer = card['body']['elements']
    assert panel['tag'] == 'collapsible_panel'
    assert panel['expanded'] is False
    assert panel['elements'][0]['content'] == 'first thought\n\nsecond thought'
    assert answer['content'] == 'first answer\n\nfinal answer'
    assert 'AI' in footer['columns'][0]['elements'][0]['content']
    assert footer['columns'][1]['elements'][0]['icon']['tag'] == 'custom_icon'


def test_lark_live_preview_is_bounded_but_final_reasoning_is_complete():
    from langbot.pkg.platform.adapters.lark.stream_card import build_card, streaming_text

    thought = 'reasoning ' * 200
    content = '<think>' + thought + '</thi'
    assert len(streaming_text(content)) < 450
    assert '</thi' not in streaming_text(content)
    card = build_card(content)
    assert card['body']['elements'][0]['elements'][0]['content'] == thought.strip()
    assert build_card('plain answer')['body']['elements'][0]['content'] == 'plain answer'


@pytest.mark.asyncio
async def test_lark_stream_card_creation_is_async_and_branded():
    adapter = make_adapter()
    await adapter.create_card_id('response-1')
    request = adapter.api_client.cardkit.v1.card.acreate.await_args.args[0]
    card = json.loads(request.request_body.data)
    assert 'header' not in card
    assert (
        card['body']['elements'][-1]['columns'][1]['elements'][0]['content']
        == '[LangBot](https://langbot.app?utm_source=feishu&utm_medium=bot_card&utm_campaign=langbot)'
    )
    assert card['config']['streaming_mode'] is True
    assert card['body']['elements'][0]['element_id'] == 'streaming_txt'


@pytest.mark.parametrize('thread_id', [None, 'omt_1'])
@pytest.mark.parametrize('chat_type', ['group', 'p2p'])
def test_each_topic_has_its_own_session(thread_id, chat_type):
    """Core keys sessions with the legacy event, so both event forms must agree."""
    from types import SimpleNamespace as NS

    from langbot.pkg.platform.adapters.lark.adapter import LarkAdapter
    from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
    from langbot_plugin.api.entities.builtin.platform import events as platform_events
    from langbot_plugin.api.entities.builtin.platform import message as platform_message

    group = chat_type == 'group'
    event = platform_events.MessageReceivedEvent(
        type='message.received',
        adapter_name='lark-omni',
        message_id='om_1',
        message_chain=platform_message.MessageChain([platform_message.Plain(text='hi')]),
        sender=platform_entities.User(id='ou_1'),
        chat_type=platform_entities.ChatType.GROUP if group else platform_entities.ChatType.PRIVATE,
        chat_id='oc_1' if group else 'ou_1',
        group=platform_entities.UserGroup(id='oc_1', name='') if group else None,
        timestamp=0,
        source_platform_object=NS(event=NS(message=NS(thread_id=thread_id))),
    )
    expected = 'oc_1_omt_1' if group and thread_id else None
    for form in (event, event.to_legacy_event()):
        assert LarkAdapter.get_launcher_id(None, form) == expected


def _plain_text(chain: platform_message.MessageChain) -> str:
    return ''.join(component.text for component in chain if isinstance(component, platform_message.Plain))


@pytest.mark.asyncio
async def test_lark_post_keeps_paragraph_line_breaks():
    content = {
        'title': '',
        'content': [
            [{'tag': 'text', 'text': '请按步骤处理：'}],
            [{'tag': 'text', 'text': '1. '}, {'tag': 'text', 'text': '第一步', 'style': ['bold']}],
            [{'tag': 'text', 'text': '2. 第二步 '}, {'tag': 'at', 'user_id': '@_user_1', 'user_name': 'Alice'}],
            [],
            [{'tag': 'code_block', 'language': 'PYTHON', 'text': 'print(1)\nprint(2)'}],
        ],
    }
    event = await LarkEventConverter.target2yiri(
        lark_event('p2p', message_type='post', content=json.dumps(content, ensure_ascii=False)),
        DummyAPIClient(),
    )

    chain = event.message_chain
    assert _plain_text(chain) == '请按步骤处理：\n1. 第一步\n2. 第二步 \nprint(1)\nprint(2)'
    mention = next(component for component in chain if isinstance(component, platform_message.At))
    assert mention.target == 'user-mention'


CARD_SEND_SCHEMA = {
    'config': {'wide_screen_mode': True},
    'header': {'title': {'tag': 'plain_text', 'content': '告警通知'}, 'template': 'red'},
    'elements': [
        {'tag': 'div', 'text': {'tag': 'lark_md', 'content': '**服务** api 响应超时'}},
        {'tag': 'markdown', 'content': '影响范围：华东区'},
        {'tag': 'hr'},
        {
            'tag': 'column_set',
            'columns': [
                {'tag': 'column', 'elements': [{'tag': 'div', 'text': {'tag': 'plain_text', 'content': '级别 P1'}}]},
                {'tag': 'column', 'elements': [{'tag': 'markdown', 'content': '负责人 Bob'}]},
            ],
        },
        {'tag': 'div', 'fields': [{'is_short': True, 'text': {'tag': 'lark_md', 'content': '时间 10:00'}}]},
        {'tag': 'note', 'elements': [{'tag': 'plain_text', 'content': '来自监控系统'}]},
        {'tag': 'action', 'actions': [{'tag': 'button', 'text': {'tag': 'plain_text', 'content': '确认'}}]},
    ],
}

CARD_GET_SHAPE = {
    'title': '告警通知',
    'elements': [
        [{'tag': 'text', 'text': '服务 api 响应超时'}],
        [{'tag': 'text', 'text': '负责人 '}, {'tag': 'at', 'user_id': 'ou_bob', 'user_name': 'Bob'}],
        [{'tag': 'img', 'image_key': 'img_v2_x'}],
        [{'tag': 'button', 'text': '确认', 'type': 'primary'}],
    ],
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('card', 'expected'),
    [
        (
            CARD_SEND_SCHEMA,
            '告警通知\n**服务** api 响应超时\n影响范围：华东区\n级别 P1\n负责人 Bob\n时间 10:00\n来自监控系统\n确认',
        ),
        (CARD_GET_SHAPE, '告警通知\n服务 api 响应超时\n负责人 @Bob\n确认'),
        (
            {'schema': '2.0', 'body': {'elements': [{'tag': 'markdown', 'content': 'v2 正文'}]}},
            'v2 正文',
        ),
    ],
    ids=['send-schema', 'message-get-shape', 'card-v2'],
)
async def test_lark_interactive_card_extracts_text(card, expected):
    event = await LarkEventConverter.target2yiri(
        lark_event('group', message_type='interactive', content=json.dumps(card, ensure_ascii=False)),
        DummyAPIClient(),
    )

    assert _plain_text(event.message_chain) == expected


@pytest.mark.asyncio
async def test_lark_interactive_card_without_text_falls_back_to_json():
    card = {'elements': [{'tag': 'hr'}]}
    chain = await LarkMessageConverter.target2yiri(
        lark_event(message_type='interactive', content=json.dumps(card)).event.message, DummyAPIClient()
    )

    assert _plain_text(chain) == json.dumps(card)


@pytest.mark.asyncio
async def test_lark_quoted_interactive_card_uses_message_get_shape():
    client = DummyAPIClient()
    quoted = SimpleNamespace(
        message_id='card-msg',
        msg_type='interactive',
        create_time=1_714_000_000_000,
        body=SimpleNamespace(content=json.dumps(CARD_GET_SHAPE, ensure_ascii=False)),
        mentions=[],
        chat_id='chat-1',
    )
    client.im.v1.message.aget = AsyncMock(return_value=DummyResponse(SimpleNamespace(items=[quoted])))
    raw = lark_event('group', content='{"text":"总结一下这张卡片"}')
    raw.event.message.parent_id = 'card-msg'

    event = await LarkEventConverter.target2yiri(raw, client)

    quote = next(component for component in event.message_chain if isinstance(component, platform_message.Quote))
    assert _plain_text(quote.origin) == '告警通知\n服务 api 响应超时\n负责人 @Bob\n确认'


@pytest.mark.asyncio
async def test_lark_handle_message_event_downloads_once_and_strips_cached_media():
    adapter = make_adapter()
    adapter._get_bot_open_id = AsyncMock(return_value='bot-open-id')
    legacy_calls: list[platform_events.Event] = []
    eba_calls: list[platform_events.Event] = []

    async def on_legacy(event, _adapter):
        legacy_calls.append(event)

    async def on_eba(event, _adapter):
        eba_calls.append(event)

    adapter.register_listener(platform_events.GroupMessage, on_legacy)
    adapter.register_listener(platform_events.MessageReceivedEvent, on_eba)

    quoted_image = platform_message.Image(
        image_id='img-quoted',
        url='file:///tmp/lark_img-quoted.jpg',
        path='/tmp/lark_img-quoted.jpg',
        base64='data:image/jpeg;base64,QUFB',
    )
    direct_image = platform_message.Image(
        image_id='img-direct',
        url='file:///tmp/lark_img-direct.jpg',
        path='/tmp/lark_img-direct.jpg',
        base64='data:image/jpeg;base64,QkJC',
    )
    built_event = platform_events.MessageReceivedEvent(
        type='message.received',
        adapter_name='lark-omni',
        message_id='msg-media-1',
        message_chain=platform_message.MessageChain(
            [
                platform_message.Source(id='msg-media-1', time=datetime.datetime.now()),
                direct_image,
                platform_message.Quote(
                    id='msg-quoted',
                    origin=platform_message.MessageChain([quoted_image]),
                ),
            ]
        ),
        sender=platform_entities.User(id='user-1', nickname='Alice'),
        chat_type=platform_entities.ChatType.GROUP,
        chat_id='chat-1',
        group=platform_entities.UserGroup(id='chat-1', name='Team'),
        timestamp=1_714_000_000.0,
    )

    with (
        patch.object(LarkEventConverter, 'target2yiri', AsyncMock(return_value=built_event)) as mock_yiri,
        patch.object(
            LarkEventConverter, 'target2legacy', AsyncMock(side_effect=AssertionError('must not double-fetch'))
        ),
    ):
        await adapter._handle_message_event(lark_event())

    mock_yiri.assert_awaited_once()
    assert len(legacy_calls) == 1
    assert len(eba_calls) == 1

    # Dispatched live events keep their inline base64 payloads intact.
    dispatched_img = next(c for c in eba_calls[0].message_chain if isinstance(c, platform_message.Image))
    dispatched_legacy_img = next(c for c in legacy_calls[0].message_chain if isinstance(c, platform_message.Image))
    assert dispatched_img.base64 == 'data:image/jpeg;base64,QkJC'
    assert dispatched_legacy_img.base64 == 'data:image/jpeg;base64,QkJC'

    # Cached copy strips base64 recursively while preserving metadata.
    cached = await adapter.get_message('group', 'chat-1', 'msg-media-1')
    cached_img = next(c for c in cached.message_chain if isinstance(c, platform_message.Image))
    cached_quote = next(c for c in cached.message_chain if isinstance(c, platform_message.Quote))
    cached_quoted_img = next(c for c in cached_quote.origin if isinstance(c, platform_message.Image))
    assert cached_img.base64 is None
    assert cached_img.image_id == 'img-direct'
    assert cached_img.path == '/tmp/lark_img-direct.jpg'
    assert cached_quoted_img.base64 is None
    assert cached_quoted_img.image_id == 'img-quoted'


@pytest.mark.asyncio
async def test_lark_message_cache_is_bounded_and_strips_remote_fetch():
    adapter = make_adapter()
    for idx in range(adapter._MAX_MESSAGE_CACHE_SIZE + 25):
        evt = platform_events.MessageReceivedEvent(
            type='message.received',
            adapter_name='lark-omni',
            message_id=f'msg-{idx}',
            message_chain=platform_message.MessageChain([platform_message.Plain(text=f'm-{idx}')]),
            sender=platform_entities.User(id='u-1'),
            chat_type=platform_entities.ChatType.GROUP,
            chat_id='chat-1',
            group=platform_entities.UserGroup(id='chat-1', name='Team'),
            timestamp=float(idx),
        )
        adapter._cache_event(evt)

    assert len(adapter._message_cache) == adapter._MAX_MESSAGE_CACHE_SIZE
    assert 'msg-0' not in adapter._message_cache
    assert f'msg-{adapter._MAX_MESSAGE_CACHE_SIZE + 24}' in adapter._message_cache

    remote_img_item = SimpleNamespace(
        message_id='msg-remote-img',
        msg_type='image',
        create_time=1_714_000_000_000,
        body=SimpleNamespace(content='{"image_key":"img-remote"}'),
        mentions=[],
        chat_id='chat-1',
    )
    adapter.api_client.im.v1.message.aget = AsyncMock(
        return_value=DummyResponse(SimpleNamespace(items=[remote_img_item]))
    )
    with patch.object(
        LarkMessageConverter,
        '_download_resource',
        AsyncMock(
            return_value={
                'url': 'file:///tmp/lark_img-remote.jpg',
                'path': '/tmp/lark_img-remote.jpg',
                'base64': 'data:image/jpeg;base64,Q0ND',
                'size': 3,
            }
        ),
    ):
        fetched = await adapter.get_message('group', 'chat-1', 'msg-remote-img')

    fetched_img = next(c for c in fetched.message_chain if isinstance(c, platform_message.Image))
    assert fetched_img.base64 == 'data:image/jpeg;base64,Q0ND'
    cached_remote = adapter._message_cache['msg-remote-img']
    cached_remote_img = next(c for c in cached_remote.message_chain if isinstance(c, platform_message.Image))
    assert cached_remote_img.base64 is None
    assert len(adapter._message_cache) == adapter._MAX_MESSAGE_CACHE_SIZE


@pytest.mark.asyncio
async def test_lark_strip_inline_media_handles_forward_quote_and_no_op_paths():
    adapter = make_adapter()
    adapter._get_bot_open_id = AsyncMock(return_value='bot-open-id')

    # target2yiri returning None exits cleanly without caching or dispatching.
    with patch.object(LarkEventConverter, 'target2yiri', AsyncMock(return_value=None)):
        await adapter._handle_message_event(lark_event())
    assert adapter._message_cache == {}

    # Non-MessageReceivedEvent is ignored by _cache_event.
    adapter._cache_event(
        platform_events.BotRemovedFromGroupEvent(
            type='bot.removed_from_group',
            adapter_name='lark-omni',
            group=platform_entities.UserGroup(id='g-1', name='Team'),
            timestamp=1.0,
        )
    )
    assert adapter._message_cache == {}

    # Plain / metadata-only media / Quote without base64 / Forward without base64 preserve identity.
    clean_chain = platform_message.MessageChain(
        [
            platform_message.Image(image_id='img-no-b64', url='https://example.com/a.jpg'),
            platform_message.Quote(
                id='q-clean',
                origin=platform_message.MessageChain([platform_message.Plain(text='clean')]),
            ),
            platform_message.Forward(
                node_list=[
                    platform_message.ForwardMessageNode(
                        sender_id='u-1',
                        sender_name='Alice',
                        message_chain=platform_message.MessageChain([platform_message.Plain(text='hi')]),
                    ),
                    platform_message.ForwardMessageNode(
                        sender_id='u-2',
                        sender_name='Bob',
                        message_chain=platform_message.MessageChain([]),
                    ),
                ]
            ),
        ]
    )
    unchanged_chain, changed = LarkAdapter._strip_chain_inline_media(clean_chain)
    assert changed is False
    assert unchanged_chain is clean_chain

    # Forward containing mixed nodes strips only inline base64 payloads recursively.
    fwd_chain = platform_message.MessageChain(
        [
            platform_message.Forward(
                node_list=[
                    platform_message.ForwardMessageNode(
                        sender_id='u-1',
                        sender_name='Alice',
                        message_chain=platform_message.MessageChain(
                            [platform_message.Image(image_id='img-fwd', base64='data:image/jpeg;base64,QUFB')]
                        ),
                    ),
                    platform_message.ForwardMessageNode(
                        sender_id='u-2',
                        sender_name='Bob',
                        message_chain=platform_message.MessageChain([platform_message.Plain(text='plain')]),
                    ),
                    platform_message.ForwardMessageNode(
                        sender_id='u-3',
                        sender_name='Empty',
                        message_chain=platform_message.MessageChain([]),
                    ),
                ]
            )
        ]
    )
    stripped_fwd, fwd_changed = LarkAdapter._strip_chain_inline_media(fwd_chain)
    assert fwd_changed is True
    fwd_component = stripped_fwd[0]
    assert isinstance(fwd_component, platform_message.Forward)
    assert fwd_component.node_list[0].message_chain[0].base64 is None
    assert fwd_component.node_list[0].message_chain[0].image_id == 'img-fwd'
    assert fwd_component.node_list[1].message_chain[0].text == 'plain'


@pytest.mark.asyncio
async def test_lark_metadata_cache_cap_and_api_mixin_fallback():
    from langbot.pkg.platform.adapters.lark.api_impl import LarkAPIMixin

    adapter = make_adapter()
    with patch.object(LarkAdapter, '_MAX_METADATA_CACHE_SIZE', 3):
        for idx in range(5):
            adapter._cache_event(
                platform_events.MessageReceivedEvent(
                    type='message.received',
                    adapter_name='lark-omni',
                    message_id=f'meta-{idx}',
                    message_chain=platform_message.MessageChain([platform_message.Plain(text='x')]),
                    sender=platform_entities.User(id=f'user-{idx}'),
                    chat_type=platform_entities.ChatType.GROUP,
                    chat_id=f'group-{idx}',
                    group=platform_entities.UserGroup(id=f'group-{idx}', name=f'G{idx}'),
                    timestamp=float(idx),
                )
            )
    assert len(adapter._user_cache) == 3
    assert len(adapter._group_cache) == 3
    assert 'user-0' not in adapter._user_cache
    assert 'group-0' not in adapter._group_cache

    # Bare LarkAPIMixin subclass without _store_cached_message falls back to direct dict insertion.
    class BareMixin(LarkAPIMixin):
        def __init__(self):
            self._message_cache = {}
            self._user_cache = {}
            self._group_cache = {}
            self.api_client = DummyAPIClient()
            self.api_client.im.v1.message.aget = AsyncMock(
                return_value=DummyResponse(SimpleNamespace(items=[message_item('msg-bare')]))
            )
            self.app_ticket = None

        def get_app_access_token(self):
            return None

        def get_tenant_access_token(self, _tenant_key):
            return None

    bare = BareMixin()
    fetched = await bare.get_message('group', 'chat-1', 'msg-bare')
    assert bare._message_cache['msg-bare'] is fetched
