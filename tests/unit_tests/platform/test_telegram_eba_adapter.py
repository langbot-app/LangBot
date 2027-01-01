"""Telegram updates and delivery through the SDK, with an offline Bot API."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

import pytest
import telegram
import yaml
from telegram.request import HTTPXRequest

from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
from langbot.pkg.platform.adapters.telegram.adapter import TelegramAdapter
from langbot.pkg.platform.adapters.telegram.platform_api import PLATFORM_API_MAP
from langbot.pkg.platform.botmgr import RuntimeBot
from langbot.pkg.platform.sources.telegram import TelegramAdapter as LegacyTelegramAdapter
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import entities, events
from langbot_plugin.api.entities.builtin.platform.message import At, File, Image, MessageChain, Plain, Voice
from langbot_plugin.api.entities.builtin.provider.message import MessageChunk
from langbot_plugin.api.entities.builtin.runner.interaction import InteractionHandle, InteractionRequest

BOT = {'id': 999, 'is_bot': True, 'first_name': 'Bot', 'username': 'test_bot'}
USER = {'id': 456, 'is_bot': False, 'first_name': 'Sender', 'username': 'sender'}
PRIVATE = {'id': 123, 'type': 'private', 'first_name': 'Chat User'}
GROUP = {'id': -100123, 'type': 'supergroup', 'title': 'Group'}


class OfflineLogger(AbstractEventLogger):
    async def info(self, text, **kwargs):
        pass

    debug = warning = info

    async def error(self, text, **kwargs):
        pytest.fail(text)


def make_adapter(adapter_type=TelegramAdapter, *, stream=False):
    return adapter_type(
        {'token': '123456:fake', 'markdown_card': False, 'enable-stream-reply': stream},
        OfflineLogger(),
    )


def message(**fields):
    return {'message_id': 88, 'date': 1000, 'chat': PRIVATE, 'from': USER, 'text': 'hello', **fields}


class BotAPI:
    """Capture SDK-encoded requests and the messages left in the chat."""

    def __init__(self):
        self.requests = defaultdict(list)
        self.messages = {}
        self.failures = defaultdict(list)
        self.results = {}
        self.next_id = 901

    @property
    def visible(self):
        return list(self.messages.values())

    def reject(self, endpoint, description, *, retry_after=None, times=1):
        code = 429 if retry_after else 400
        body = {'ok': False, 'error_code': code, 'description': description}
        if retry_after:
            body['parameters'] = {'retry_after': retry_after}
        self.failures[endpoint].extend([(code, json.dumps(body).encode())] * times)

    async def respond(self, url, method, request_data, **kwargs):
        endpoint = url.rsplit('/', 1)[-1]
        if endpoint == 'getMe':
            return 200, json.dumps({'ok': True, 'result': BOT}).encode()
        data = request_data.parameters | {key: value[:2] for key, value in request_data.multipart_data.items()}
        self.requests[endpoint].append(data)
        if endpoint == 'sendMessage' and len(data['text'].encode('utf-16-le')) > 4096 * 2:
            self.reject(endpoint, 'Message is too long')
        if self.failures[endpoint]:
            return self.failures[endpoint].pop(0)

        result = self.results.get(endpoint, True)
        if endpoint in ('sendMessage', 'sendPhoto', 'sendDocument', 'sendVoice'):
            self.messages[data['chat_id'], self.next_id] = data
            result = message(message_id=self.next_id, chat=GROUP if data['chat_id'] < 0 else PRIVATE)
            self.next_id += 1
        elif endpoint == 'editMessageText':
            self.messages[data['chat_id'], data['message_id']] = data
        elif endpoint == 'deleteMessage':
            del self.messages[data['chat_id'], data['message_id']]
        return 200, json.dumps({'ok': True, 'result': result}).encode()


@pytest.fixture
def api(monkeypatch):
    for key in ('ALL_PROXY', 'HTTPS_PROXY', 'HTTP_PROXY', 'all_proxy', 'https_proxy', 'http_proxy'):
        monkeypatch.delenv(key, raising=False)
    api = BotAPI()
    monkeypatch.setattr(HTTPXRequest, 'do_request', api.respond)
    return api


@pytest.fixture
async def adapter(api):
    instance = make_adapter(stream=True)
    async with instance.application:
        instance.bot_account_id = instance.bot.username
        yield instance


async def dispatch(adapter, **payload):
    update = telegram.Update.de_json({'update_id': 1000, **payload}, adapter.bot)
    await adapter.application.process_update(update)


@pytest.fixture
def receive(adapter):
    inbox = []

    async def listener(event, adapter):
        inbox.append(event)

    adapter.register_listener(events.EBAEvent, listener)

    async def one(**payload):
        await dispatch(adapter, **payload)
        assert len(inbox) == 1, f'Expected one event for {next(iter(payload))}, received {len(inbox)}'
        return inbox.pop()

    return one


@pytest.fixture
async def source(receive):
    return await receive(message=message())


def assert_plugin_event(event, name):
    plugin_event = RuntimeBot._eba_event_to_plugin_event(event)
    assert plugin_event.model_dump()['event_name'] == name


async def test_telegram_listener_priority_and_fallback(adapter):
    received = []

    async def specific(event, adapter):
        received.append('specific')

    async def standard(event, adapter):
        received.append('standard')

    async def wildcard(event, adapter):
        received.append('wildcard')

    adapter.register_listener(events.Event, wildcard)
    adapter.register_listener(events.EBAEvent, standard)
    adapter.register_listener(events.MessageReceivedEvent, specific)
    await dispatch(adapter, message=message())
    await dispatch(adapter, edited_message=message(text='edit'))
    adapter.unregister_listener(events.EBAEvent, standard)
    await dispatch(adapter, edited_message=message(text='next'))
    assert received == ['specific', 'standard', 'wildcard']


def test_telegram_capabilities_match_manifest(adapter):
    path = Path(__file__).parents[3] / 'src/langbot/pkg/platform/adapters/telegram/manifest.yaml'
    spec = yaml.safe_load(path.read_text(encoding='utf-8'))['spec']
    assert set(adapter.get_supported_events()) == set(spec['supported_events'])
    assert {'message.deleted', 'group.info_updated'}.isdisjoint(adapter.get_supported_events())
    apis = spec['supported_apis']
    assert set(adapter.get_supported_apis()) == set(apis['required'] + apis['optional'])
    assert set(PLATFORM_API_MAP) == {item['action'] for item in spec['platform_specific_apis']}


async def test_telegram_message_and_edited_message(receive):
    event = await receive(
        message=message(text='hello @test_bot', entities=[{'type': 'mention', 'offset': 6, 'length': 9}])
    )
    assert isinstance(event, events.MessageReceivedEvent)
    assert event.type == 'message.received'
    assert event.chat_type == entities.ChatType.PRIVATE
    assert (event.chat_id, event.sender.id, event.thread_id) == (123, 456, None)
    mention, text = event.message_chain
    assert isinstance(mention, At)
    assert isinstance(text, Plain) and text.text == 'hello '
    assert_plugin_event(event, 'MessageReceived')

    edited = await receive(edited_message=message(chat=GROUP, text='edited', edit_date=1001))
    assert isinstance(edited, events.MessageEditedEvent)
    assert edited.type == 'message.edited'
    assert edited.chat_type == entities.ChatType.GROUP
    assert edited.group.name == 'Group'
    assert str(edited.new_content) == 'edited'


@pytest.mark.parametrize('chat', [PRIVATE, GROUP])
@pytest.mark.parametrize('is_topic', [True, False, None])
async def test_telegram_converter_distinguishes_topics_from_ordinary_replies(receive, chat, is_topic):
    fields = {} if is_topic is None else {'is_topic_message': is_topic}
    root = message(chat=chat, message_id=7)
    event = await receive(message=message(chat=chat, message_thread_id=7, reply_to_message=root, **fields))
    assert event.thread_id == ('7' if is_topic else None)
    assert (event.chat_id, event.sender.id) == (chat['id'], USER['id'])


@pytest.fixture(params=[LegacyTelegramAdapter, TelegramAdapter], ids=['legacy', 'omni'])
def group_adapter(request, api):
    return make_adapter(request.param, stream=True)


@pytest.fixture(
    params=[
        pytest.param((False, {}, None), id='ordinary-implicit'),
        pytest.param((False, {'is_topic_message': False}, None), id='ordinary-explicit'),
        pytest.param((True, {}, None), id='forum-general'),
        pytest.param((True, {'is_topic_message': True}, 7), id='forum-topic'),
    ]
)
async def group_reply(request, group_adapter):
    # Telegram also supplies the root message id outside forum topics.
    forum, fields, thread = request.param
    chat = dict(GROUP, is_forum=forum)
    root = message(chat=chat, message_id=7)
    reply = message(chat=chat, message_id=10, message_thread_id=7, reply_to_message=root, **fields)
    inbox = []

    async def listener(event, adapter):
        inbox.append(event)

    group_adapter.register_listener(events.GroupMessage, listener)
    async with group_adapter.application:
        await dispatch(group_adapter, message=reply)
        (event,) = inbox
        yield event, thread


async def test_telegram_group_reply_session_and_access(group_adapter, group_reply, api):
    event, thread = group_reply
    assert event.sender.group.id == -100123
    if isinstance(group_adapter, TelegramAdapter):
        assert event.sender.id == 456
    launcher = group_adapter.get_launcher_id(event) or event.group.id
    policy = schema.neutral_policy()
    policy['trigger']['access-control'] = {'mode': 'whitelist', 'blacklist': [], 'whitelist': ['group_-100123']}
    verdict = MessagePolicyRuntime(None, policy).check_access('group', launcher, event.sender.id)
    assert verdict.allowed, verdict.console_notice
    assert launcher == (-100123 if thread is None else '-100123#7'), 'Telegram reply selected the wrong group session'

    await group_adapter.reply_message(event, MessageChain([Plain(text='answer')]), quote_origin=True)
    await group_adapter.create_message_card('stream', event)
    reply, card = api.visible
    assert reply['text'] == 'answer'
    assert reply['reply_parameters']['message_id'] == 10
    for sent in (reply, card):
        assert sent['chat_id'] == -100123
        assert sent.get('message_thread_id') == thread


def member_change(old, new):
    return {'chat': GROUP, 'from': USER, 'date': 1000, 'old_chat_member': old, 'new_chat_member': new}


async def test_telegram_member_joined(receive):
    member = {'id': 2, 'is_bot': False, 'first_name': 'Member'}
    event = await receive(
        chat_member=member_change({'user': member, 'status': 'left'}, {'user': member, 'status': 'member'})
    )
    assert isinstance(event, events.MemberJoinedEvent)
    assert event.type == 'group.member_joined'
    assert (event.member.id, event.inviter.id, event.group.id) == (2, 456, -100123)
    assert_plugin_event(event, 'GroupMemberJoined')


def restricted(until=0, can_send=False):
    return {
        'user': BOT,
        'status': 'restricted',
        'is_member': True,
        'until_date': until,
        'can_send_messages': can_send,
        'can_send_audios': False,
        'can_send_documents': False,
        'can_send_photos': False,
        'can_send_videos': False,
        'can_send_video_notes': False,
        'can_send_voice_notes': False,
        'can_send_polls': False,
        'can_send_other_messages': False,
        'can_add_web_page_previews': False,
        'can_change_info': False,
        'can_invite_users': False,
        'can_pin_messages': False,
        'can_manage_topics': False,
        'can_edit_tag': False,
        'can_react_to_messages': False,
    }


@pytest.mark.parametrize('until, expected', [(0, None), (1060, 60), (900, 0)])
async def test_restriction_duration_uses_event_time(receive, until, expected):
    event = await receive(my_chat_member=member_change({'user': BOT, 'status': 'member'}, restricted(until)))
    assert isinstance(event, events.BotMutedEvent)
    assert event.duration == expected


async def test_telegram_bot_membership_changes(receive):
    member = {'user': BOT, 'status': 'member'}
    invited = await receive(my_chat_member=member_change({'user': BOT, 'status': 'left'}, member))
    assert isinstance(invited, events.BotInvitedToGroupEvent)
    for restored in (member, restricted(can_send=True)):
        event = await receive(my_chat_member=member_change(restricted(), restored))
        assert isinstance(event, events.BotUnmutedEvent)
        assert_plugin_event(event, 'BotUnmuted')
    kicked = {'user': BOT, 'status': 'kicked', 'until_date': 0}
    removed = await receive(my_chat_member=member_change(restricted(), kicked))
    assert isinstance(removed, events.BotRemovedFromGroupEvent)


@pytest.mark.parametrize('old, new, added', [('', '👍', True), ('👍', '', False), ('👍❤', '❤', False)])
async def test_telegram_reaction_change(receive, old, new, added):
    event = await receive(
        message_reaction={
            'chat': GROUP,
            'message_id': 77,
            'date': 1000,
            'user': USER,
            'old_reaction': [{'type': 'emoji', 'emoji': emoji} for emoji in old],
            'new_reaction': [{'type': 'emoji', 'emoji': emoji} for emoji in new],
        }
    )
    assert isinstance(event, events.MessageReactionEvent)
    assert event.reaction == '👍'
    assert event.is_add is added
    assert_plugin_event(event, 'MessageReactionReceived')


def callback(data, **fields):
    return {'id': 'cb', 'from': USER, 'chat_instance': 'ci', 'data': data, 'message': message(**fields)}


async def test_telegram_ordinary_and_malformed_buttons(adapter, receive, api):
    event = await receive(callback_query=callback('button-data'))
    assert isinstance(event, events.PlatformSpecificEvent)
    assert event.action == 'callback_query'
    assert event.data['callback_query_id'] == 'cb'
    assert event.data['data'] == 'button-data'
    assert_plugin_event(event, 'PlatformSpecificEventReceived')

    await dispatch(adapter, callback_query=callback('lbi:token:a:not-an-index'))
    (alert,) = api.requests['answerCallbackQuery']
    assert alert['callback_query_id'] == 'cb'
    assert alert['show_alert'] is True
    # An invalid action must not reach the host as a submission.
    event = await receive(callback_query=callback('lbi:token:f:1:3'))
    assert event.raw_submission == {'callback_token': 'token', 'field_ref': 1, 'option_ref': 3}


@pytest.mark.parametrize(
    'fields, target',
    [({}, '-100123'), ({'is_topic_message': False}, '-100123'), ({'is_topic_message': True}, '-100123#7')],
    ids=['ordinary-implicit', 'ordinary-explicit', 'forum-topic'],
)
async def test_telegram_button_submission_preserves_scope(receive, api, fields, target):
    query = callback('lbi:token:a:2', chat=GROUP, message_thread_id=7, **fields)
    event = await receive(callback_query=query)
    assert isinstance(event, events.InteractionCallbackEvent)
    assert (event.callback_token, event.raw_submission['action_ref']) == ('token', 2)
    assert (event.actor_id, event.target_type, event.target_id) == ('456', 'group', target)
    answers = api.requests['answerCallbackQuery']
    assert [item['callback_query_id'] for item in answers] == ['cb']
    assert not answers[0].get('show_alert')
    (clear,) = api.requests['editMessageReplyMarkup']
    assert (clear['chat_id'], clear['message_id']) == (-100123, 88)
    assert not clear.get('reply_markup')


async def test_telegram_interaction_expiry_updates_the_original_message(adapter, api):
    request = InteractionRequest(
        interaction_id='form-1',
        kind='choice',
        title='Approve?',
        actions=[
            {'id': 'approve', 'label': 'Approve', 'style': 'primary'},
            {'id': 'reject', 'label': 'Reject', 'style': 'danger'},
        ],
        fallback_text='Reply approve or reject.',
    )
    result = await adapter.send_interaction('group', '-100123#7', request, 'token')
    assert isinstance(result, InteractionHandle)
    assert result.message_id == 901 and result.rich
    (sent,) = api.visible
    assert (sent['chat_id'], sent['message_thread_id']) == (-100123, 7)
    buttons = sent['reply_markup']['inline_keyboard']
    assert [row[0]['callback_data'] for row in buttons] == ['lbi:token:a:0', 'lbi:token:a:1']
    await adapter.update_interaction(result, 'expired')
    assert set(api.messages) == {(-100123, result.message_id)}
    updated = api.messages[-100123, result.message_id]
    assert updated['text'] == 'Approve?\n\nExpired'
    assert not updated.get('reply_markup')


async def test_telegram_interaction_select_and_text_fallback(adapter, api):
    field = {
        'id': 'priority',
        'label': 'Priority',
        'type': 'select',
        'options': [{'value': 'urgent', 'label': 'Urgent'}],
    }
    params = {
        'interaction_id': 'form-1',
        'title': 'Choose priority',
        'fields': [field],
        'fallback_text': 'Reply with a priority.',
    }
    rich = await adapter.send_interaction('person', '123', InteractionRequest(**params), 'token')
    field['type'] = 'text'
    fallback = await adapter.send_interaction('person', '123', InteractionRequest(**params), 'token')
    assert rich.rich and not fallback.rich
    select, text = api.visible
    assert select['reply_markup']['inline_keyboard'][0][0]['callback_data'] == 'lbi:token:f:0:0'
    assert not text.get('reply_markup')
    assert params['fallback_text'] in text['text']


async def test_telegram_platform_actions_and_results(adapter, api):
    api.results.update(
        getChatAdministrators=[{'user': USER, 'status': 'creator', 'custom_title': 'Boss', 'is_anonymous': False}],
        getChatMemberCount=3,
        createChatInviteLink={
            'invite_link': 'https://t.me/+abc',
            'creator': USER,
            'creates_join_request': False,
            'is_primary': False,
            'is_revoked': False,
            'name': 'invite',
        },
    )
    for action, endpoint, params in [
        ('pin_message', 'pinChatMessage', {'message_id': 2}),
        ('unpin_message', 'unpinChatMessage', {'message_id': 2}),
        ('unpin_all_messages', 'unpinAllChatMessages', {}),
        ('set_chat_title', 'setChatTitle', {'title': 'New'}),
        ('set_chat_description', 'setChatDescription', {'description': 'Desc'}),
        ('send_chat_action', 'sendChatAction', {'action': 'typing'}),
    ]:
        args = {'chat_id': -100123, **params}
        assert await adapter.call_platform_api(action, args) == {'ok': True}
        (request,) = api.requests[endpoint]
        assert args.items() <= request.items()
    assert not api.requests['pinChatMessage'][0].get('disable_notification')

    target = {'chat_id': -100123}
    admins = await adapter.call_platform_api('get_chat_administrators', target)
    (admin,) = admins['administrators']
    assert (admin['user_id'], admin['custom_title']) == (456, 'Boss')
    assert await adapter.call_platform_api('get_chat_member_count', target) == {'count': 3}
    invite = await adapter.call_platform_api('create_chat_invite_link', dict(target, name='invite'))
    assert invite['invite_link'] == 'https://t.me/+abc'
    for endpoint in ('getChatAdministrators', 'getChatMemberCount', 'createChatInviteLink'):
        (request,) = api.requests[endpoint]
        assert request['chat_id'] == -100123
    assert api.requests['createChatInviteLink'][0]['name'] == 'invite'
    assert await adapter.call_platform_api('answer_callback_query', {'callback_query_id': 'cb'}) == {'ok': True}
    (answer,) = api.requests['answerCallbackQuery']
    assert answer['callback_query_id'] == 'cb' and not answer.get('show_alert')
    assert not answer.get('text') and not answer.get('url')


async def test_telegram_unmute_member_restores_media_permissions(adapter, api):
    await adapter.unmute_member(group_id=-100123, user_id=456)
    (request,) = api.requests['restrictChatMember']
    assert (request['chat_id'], request['user_id']) == (-100123, 456)
    for name in ('can_send_messages', 'can_send_photos', 'can_send_documents'):
        assert request['permissions'][name] is True


def media():
    return [
        Image(base64='data:image/png;base64,aW1hZ2U='),
        File(name='result.txt', base64='data:text/plain;base64,cmVzdWx0'),
        Voice(base64='data:audio/ogg;base64,T2dnUy12b2ljZQ==', length=3),
    ]


def assert_quoted_media(api):
    (photo,) = api.requests['sendPhoto']
    (document,) = api.requests['sendDocument']
    (voice,) = api.requests['sendVoice']
    for part in (photo, document, voice):
        assert part['chat_id'] == 123
        assert part['reply_parameters']['message_id'] == 88
    assert photo['photo'][1] == b'image'
    assert document['document'] == ('result.txt', b'result')
    assert voice['voice'] == ('voice.ogg', b'OggS-voice')
    assert voice['duration'] == 3


async def test_telegram_quoted_reply_returns_all_delivered_ids(adapter, api, source):
    chain = MessageChain([Plain(text='reply text'), *media()])
    result = await adapter.reply_message(source, chain, quote_origin=True)
    (text,) = api.requests['sendMessage']
    assert text['text'] == 'reply text'
    assert text['reply_parameters']['message_id'] == 88
    assert_quoted_media(api)
    assert isinstance(result, events.MessageResult)
    assert result.message_id == 904
    assert result.raw == {'message_ids': [901, 902, 903, 904]}


async def test_telegram_proactive_send_to_topic(adapter, api):
    result = await adapter.send_message('group', '-100123#7', MessageChain([Plain(text='hello')]))
    (sent,) = api.visible
    assert (sent['chat_id'], sent['message_thread_id'], sent['text']) == (-100123, 7, 'hello')
    assert isinstance(result, events.MessageResult)
    assert result.message_id == 901
    assert result.raw == {'message_ids': [901]}


@pytest.mark.parametrize('quote', [None, False, True])
@pytest.mark.parametrize('topic', [None, 7])
async def test_telegram_recovered_reply_preserves_target_quote_and_file(adapter, api, quote, topic):
    target_id = '-100123' + (f'#{topic}' if topic else '')
    context = {'delivery': {'reply_target': {'target_type': 'group', 'target_id': target_id, 'message_id': '88'}}}
    if quote is not None:
        context['quote_origin'] = quote
    chain = MessageChain([Plain(text='recovered'), File(name='result.txt', base64='ZXZpZGVuY2U=')])
    result = await adapter.reply_to_event(context=context, target_type='group', target_id=target_id, message=chain)
    text, file = api.visible
    for part in (text, file):
        assert part['chat_id'] == -100123
        assert part.get('message_thread_id') == topic
        assert part.get('reply_parameters', {}).get('message_id') == (88 if quote else None)
    assert text['text'] == 'recovered'
    assert file['document'] == ('result.txt', b'evidence')
    assert result.message_id == 902


async def test_telegram_recovered_quote_requires_original_message(adapter, api):
    with pytest.raises(ValueError, match='message ID is required'):
        await adapter.reply_to_event(
            context={'quote_origin': True, 'delivery': {'reply_target': {'target_id': '-100123#7'}}},
            target_type='group',
            target_id='-100123#7',
            message=MessageChain([Plain(text='recovered')]),
        )
    assert not api.requests


@pytest.mark.parametrize('reply', [False, True])
async def test_rejected_photo_falls_back_without_resending_other_attachments(adapter, api, source, reply):
    api.reject('sendPhoto', 'Image_process_failed')
    photo, doc, _ = media()
    chain = MessageChain([doc, photo])
    if reply:
        result = await adapter.reply_message(source, chain, quote_origin=True)
    else:
        result = await adapter.send_message('private', '123', chain)
    assert result.message_id == 902
    assert [item['document'] for item in api.visible] == [('result.txt', b'result'), ('image', b'image')]
    if reply:
        assert api.visible[-1]['reply_parameters']['message_id'] == 88


@pytest.mark.parametrize('unit', ['a line of text\n', 'x', '😀'])
async def test_text_over_the_telegram_limit_is_split_without_losing_content(adapter, api, unit):
    text = unit * (9000 // len(unit))
    result = await adapter.reply_to_event(
        context={'quote_origin': True, 'delivery': {'reply_target': {'message_id': '7'}}},
        target_type='person',
        target_id='123',
        message=MessageChain([Plain(text=text)]),
    )
    assert ''.join(item['text'] for item in api.visible) == text
    assert len(api.visible) > 1
    first, *others = api.visible
    assert first['reply_parameters']['message_id'] == 7
    assert all('reply_parameters' not in part for part in others)
    assert result.raw['message_ids'] == [message_id for _, message_id in api.messages]


async def test_other_bad_requests_are_not_split(adapter, api):
    api.reject('sendMessage', 'Chat not found')
    with pytest.raises(telegram.error.BadRequest, match='Chat not found'):
        await adapter.send_message('person', '123', MessageChain([Plain(text='hello')]))
    assert len(api.requests['sendMessage']) == 1


async def deliver(adapter, source, parts, *, final=False, tools=None):
    chunk = MessageChunk(
        role='assistant', resp_message_id='stream', msg_sequence=2 if final else 1, tool_calls=tools, is_final=final
    )
    await adapter.reply_message_chunk(source, chunk, MessageChain(parts), quote_origin=True, is_final=final)


@pytest.mark.parametrize('with_text', [True, False])
async def test_stream_completion_delivers_attachments_once(adapter, api, source, with_text):
    await adapter.create_message_card('stream', source)
    parts = ([Plain(text='done')] if with_text else []) + media()
    await deliver(adapter, source, parts)
    assert len(api.visible) == 1
    # A tool turn may end before the reply. Its attachments must still wait.
    tools = [{'id': 'lookup', 'type': 'function', 'function': {'name': 'lookup', 'arguments': '{}'}}]
    await deliver(adapter, source, parts, final=True, tools=tools)
    assert len(api.visible) == 1
    await deliver(adapter, source, parts, final=True)
    await deliver(adapter, source, parts, final=True)
    assert_quoted_media(api)
    assert [item['text'] for item in api.visible if 'text' in item] == (['done'] if with_text else [])


async def test_stream_final_edit_ignores_message_not_modified(adapter, api, source):
    await adapter.create_message_card('stream', source)
    parts = [Plain(text='answer')]
    await deliver(adapter, source, parts)
    api.reject('editMessageText', 'Message is not modified: specified new message content is unchanged')
    await deliver(adapter, source, parts, final=True)
    await deliver(adapter, source, [Plain(text='late')], final=True)
    assert [item['text'] for item in api.visible] == ['answer']


async def test_stream_edit_still_raises_other_bad_requests(adapter, api, source):
    await adapter.create_message_card('stream', source)
    api.reject('editMessageText', 'Message to edit not found')
    with pytest.raises(telegram.error.BadRequest, match='not found'):
        await deliver(adapter, source, [Plain(text='answer')], final=True)


@pytest.mark.parametrize(
    'delay, final, waits', [(2, True, 1), (1, False, 0), (61, True, 0), (25, True, 2), (1, True, 3)]
)
async def test_stream_edit_flood_control(adapter, api, source, monkeypatch, delay, final, waits):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    await adapter.create_message_card('stream', source)
    api.reject('editMessageText', 'Too many requests', retry_after=delay, times=1 if delay == 2 else 5)
    with monkeypatch.context() as clock:
        clock.setattr('asyncio.sleep', sleep)
        delivery = deliver(adapter, source, [Plain(text='answer')], final=final)
        if final and delay != 2:
            with pytest.raises(telegram.error.RetryAfter):
                await delivery
        else:
            await delivery
    assert slept == [delay] * waits
    edits = api.requests['editMessageText']
    assert [item['message_id'] for item in edits] == [901] * (waits + 1)
    assert len(api.requests['sendMessage']) == 1
    if delay == 2:
        await deliver(adapter, source, [Plain(text='late')], final=True)
        assert [item['text'] for item in api.visible] == ['answer']
    elif not final:
        api.failures.clear()
        await deliver(adapter, source, [Plain(text='final')], final=True)
        assert [item['text'] for item in api.visible] == ['final']


@pytest.mark.parametrize('with_file', [False, True])
@pytest.mark.parametrize(
    'texts, tool_calls',
    [
        pytest.param(['alpha', 'beta'], None, id='pair'),
        pytest.param(['alpha', 'beta', 'gamma'], None, id='triple'),
        pytest.param(['alpha', 'beta', 'gamma'], [], id='empty-tools'),
    ],
)
async def test_stream_preserves_text_parts_in_order(adapter, api, source, with_file, texts, tool_calls):
    parts = [Plain(text=text) for text in texts]
    if with_file:
        parts.insert(1, File(name='report.txt', base64='b2s='))
    await adapter.reply_message(source, MessageChain(parts))
    expected = [item['text'] for item in api.visible if 'text' in item]
    assert expected == texts

    start = len(api.visible)
    await adapter.create_message_card('stream', source)
    await deliver(adapter, source, parts, tools=tool_calls)
    assert len(api.visible) == start + 1
    await deliver(adapter, source, parts, final=True, tools=tool_calls)
    streamed = api.visible[start:]
    assert [item['text'] for item in streamed if 'text' in item] == expected, 'stream changed the text sequence'
    assert all('parse_mode' not in part for part in streamed)
    assert all(part['reply_parameters']['message_id'] == 88 for part in streamed[1:])
    assert [part['document'] for part in streamed if 'document' in part] == (
        [('report.txt', b'ok')] if with_file else []
    )
    await deliver(adapter, source, [Plain(text='late')], final=True)
    assert api.visible[start:] == streamed


@pytest.mark.parametrize('visible', [False, True], ids=['placeholder', 'visible'])
@pytest.mark.parametrize('with_file, tools', [(False, None), (True, None), (True, [])])
async def test_telegram_stream_keeps_visible_updates_on_empty_completion(
    adapter, api, source, visible, with_file, tools
):
    await adapter.create_message_card('stream', source)
    if visible:
        await deliver(adapter, source, [Plain(text='answer')])
    parts = [File(name='report.txt', base64='b2s=')] if with_file else []
    await deliver(adapter, source, parts, final=True, tools=tools)
    await deliver(adapter, source, [Plain(text='late')], final=True)
    assert [part['text'] for part in api.visible if 'text' in part] == (['answer'] if visible else [])
    assert [part['document'] for part in api.visible if 'document' in part] == (
        [('report.txt', b'ok')] if with_file else []
    )
    assert len(api.requests['sendMessage']) == 1


async def test_telegram_failed_placeholder_does_not_resend_on_late_chunk(adapter, api, source):
    api.reject('sendMessage', 'Chat not found')
    with pytest.raises(telegram.error.BadRequest, match='Chat not found'):
        await adapter.create_message_card('stream', source)
    await deliver(adapter, source, [Plain(text='answer')], final=True)
    (attempted,) = api.requests['sendMessage']
    assert (attempted['chat_id'], attempted['text']) == (123, 'Thinking...')
    assert not api.visible
