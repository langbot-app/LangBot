from __future__ import annotations

import base64
import datetime
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
import telegram
from telegram.ext import CallbackQueryHandler, ChatMemberHandler, MessageHandler, MessageReactionHandler

from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
from langbot.pkg.platform.adapters.telegram.event_converter import TelegramEventConverter
from langbot.pkg.platform.adapters.telegram.platform_api import PLATFORM_API_MAP
from langbot.pkg.platform.adapters.telegram.adapter import TelegramAdapter
from langbot.pkg.platform.adapters.telegram.interaction import (
    interaction_event_from_update,
    parse_interaction_callback,
)
from langbot.pkg.platform.botmgr import RuntimeBot
from langbot.pkg.platform.sources.telegram import TelegramAdapter as LegacyTelegramAdapter
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.runner.interaction import InteractionRequest, InteractionHandle
from langbot_plugin.api.entities import events as plugin_events


@pytest.fixture(autouse=True)
def clear_proxy_env(monkeypatch):
    for key in ('ALL_PROXY', 'HTTPS_PROXY', 'HTTP_PROXY', 'all_proxy', 'https_proxy', 'http_proxy'):
        monkeypatch.delenv(key, raising=False)


class DummyLogger(AbstractEventLogger):
    async def info(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def debug(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def warning(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def error(self, text, images=None, message_session_id=None, no_throw=True):
        pass


def make_adapter() -> TelegramAdapter:
    return TelegramAdapter(
        {
            'token': '123456:ABCDEF_fake_token_for_object_parsing',
            'markdown_card': False,
            'enable-stream-reply': False,
        },
        DummyLogger(),
    )


def make_update(data: dict) -> telegram.Update:
    payload = {'update_id': 1000, **data}
    return telegram.Update.de_json(payload, make_adapter().bot)


def base_message_payload(**overrides):
    payload = {
        'message_id': 10,
        'date': int(datetime.datetime.now(datetime.UTC).timestamp()),
        'chat': {'id': 123, 'type': 'private', 'first_name': 'Chat User'},
        'from': {'id': 456, 'is_bot': False, 'first_name': 'Sender', 'username': 'sender'},
        'text': 'hello',
    }
    payload.update(overrides)
    return payload


def test_telegram_adapter_registers_all_declared_update_handlers():
    adapter = make_adapter()

    handlers = adapter.application.handlers[0]

    assert sum(isinstance(handler, MessageHandler) for handler in handlers) == 2
    assert sum(isinstance(handler, ChatMemberHandler) for handler in handlers) == 2
    assert any(isinstance(handler, CallbackQueryHandler) for handler in handlers)
    assert any(isinstance(handler, MessageReactionHandler) for handler in handlers)


@pytest.mark.asyncio
async def test_telegram_adapter_dispatches_only_most_specific_eba_listener():
    adapter = make_adapter()
    calls: list[str] = []

    async def wildcard_listener(event, adapter):
        calls.append('event')

    async def eba_listener(event, adapter):
        calls.append('eba')

    async def message_listener(event, adapter):
        calls.append('message.received')

    adapter.register_listener(platform_events.Event, wildcard_listener)
    adapter.register_listener(platform_events.EBAEvent, eba_listener)
    adapter.register_listener(platform_events.MessageReceivedEvent, message_listener)

    event = platform_events.MessageReceivedEvent(
        message_id=1,
        message_chain=platform_message.MessageChain([platform_message.Plain(text='hello')]),
        sender=platform_entities.User(id=1),
        chat_id=1,
    )

    await adapter._dispatch_eba_event(event)

    assert calls == ['message.received']


@pytest.mark.asyncio
async def test_telegram_adapter_dispatch_falls_back_to_eba_then_event_listener():
    adapter = make_adapter()
    calls: list[str] = []

    async def wildcard_listener(event, adapter):
        calls.append('event')

    async def eba_listener(event, adapter):
        calls.append('eba')

    adapter.register_listener(platform_events.Event, wildcard_listener)
    adapter.register_listener(platform_events.EBAEvent, eba_listener)

    event = platform_events.MessageEditedEvent(
        message_id=1,
        new_content=platform_message.MessageChain([platform_message.Plain(text='edited')]),
        editor=platform_entities.User(id=1),
        chat_id=1,
    )

    await adapter._dispatch_eba_event(event)
    assert calls == ['eba']

    adapter.unregister_listener(platform_events.EBAEvent, eba_listener)
    await adapter._dispatch_eba_event(event)
    assert calls == ['eba', 'event']


def test_telegram_supported_events_match_manifest():
    adapter_events = make_adapter().get_supported_events()
    manifest_path = (
        pathlib.Path(__file__).parents[3]
        / 'src'
        / 'langbot'
        / 'pkg'
        / 'platform'
        / 'adapters'
        / 'telegram'
        / 'manifest.yaml'
    )
    manifest_events = yaml.safe_load(manifest_path.read_text(encoding='utf-8'))['spec']['supported_events']

    assert adapter_events == manifest_events
    assert 'message.deleted' not in adapter_events
    assert 'group.info_updated' not in adapter_events


def test_telegram_interaction_callback_parser_uses_compact_indexes():
    assert parse_interaction_callback('lbi:token:a:2') == {
        'callback_token': 'token',
        'action_ref': 2,
    }
    assert parse_interaction_callback('lbi:token:f:1:3') == {
        'callback_token': 'token',
        'field_ref': 1,
        'option_ref': 3,
    }
    assert parse_interaction_callback('ordinary-button') is None
    with pytest.raises(ValueError, match='invalid Telegram interaction callback'):
        parse_interaction_callback('lbi:token:a:not-an-index')


@pytest.mark.asyncio
async def test_telegram_interaction_request_renders_action_buttons_and_thread_target():
    adapter = make_adapter()
    sent = SimpleNamespace(message_id=321)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=sent))
    object.__setattr__(adapter, 'bot', bot)

    result = await adapter.send_interaction(
        'group',
        '-1001#7',
        InteractionRequest.model_validate(
            {
                'interaction_id': 'form-1',
                'kind': 'choice',
                'title': 'Approve?',
                'actions': [
                    {'id': 'approve', 'label': 'Approve', 'style': 'primary'},
                    {'id': 'reject', 'label': 'Reject', 'style': 'danger'},
                ],
                'fallback_text': 'Reply approve or reject.',
            }
        ),
        'callback-token',
    )

    assert isinstance(result, InteractionHandle)
    assert result.message_id == 321 and result.rich is True
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs['chat_id'] == -1001
    assert kwargs['message_thread_id'] == 7
    buttons = kwargs['reply_markup'].inline_keyboard
    assert buttons[0][0].callback_data == 'lbi:callback-token:a:0'
    assert buttons[1][0].callback_data == 'lbi:callback-token:a:1'


@pytest.mark.asyncio
async def test_telegram_interaction_request_renders_select_or_falls_back():
    adapter = make_adapter()
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
    object.__setattr__(adapter, 'bot', bot)
    base_params = {
        'callback_token': 'callback-token',
        'reply_target': {'target_type': 'person', 'target_id': '123'},
        'request': {
            'interaction_id': 'form-1',
            'title': 'Choose priority',
            'fields': [
                {
                    'id': 'priority',
                    'label': 'Priority',
                    'type': 'select',
                    'options': [{'value': 'urgent', 'label': 'Urgent'}],
                }
            ],
            'fallback_text': 'Reply with a priority.',
        },
    }

    result = await adapter.send_interaction(
        'person', '123', InteractionRequest.model_validate(base_params['request']), 'callback-token'
    )
    assert result.rich is True
    button = bot.send_message.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
    assert button.callback_data == 'lbi:callback-token:f:0:0'

    base_params['request']['fields'][0]['type'] = 'text'
    result = await adapter.send_interaction(
        'person', '123', InteractionRequest.model_validate(base_params['request']), 'callback-token'
    )
    assert result.rich is False
    kwargs = bot.send_message.await_args.kwargs
    assert 'reply_markup' not in kwargs
    assert 'Reply with a priority.' in kwargs['text']


@pytest.mark.asyncio
async def test_telegram_update_interaction_removes_buttons():
    adapter = make_adapter()
    bot = SimpleNamespace(edit_message_text=AsyncMock())
    object.__setattr__(adapter, 'bot', bot)
    handle = InteractionHandle(
        message_id=321,
        context={
            'target_id': '-1001#7',
            'request': {'title': 'Approve?'},
        },
    )

    assert 'update_interaction' in adapter.get_supported_apis()
    await adapter.update_interaction(handle, 'expired')

    bot.edit_message_text.assert_awaited_once_with(
        chat_id=-1001,
        message_id=321,
        text='Approve?\n\nExpired',
        reply_markup=None,
    )


@pytest.mark.parametrize(
    ('topic_fields', 'expected_target'),
    [({}, '-1001'), ({'is_topic_message': False}, '-1001'), ({'is_topic_message': True}, '-1001#7')],
    ids=['ordinary-implicit', 'ordinary-explicit', 'forum-topic'],
)
def test_telegram_interaction_callback_builds_scoped_host_event(topic_fields, expected_target):
    update = SimpleNamespace(
        callback_query=SimpleNamespace(
            message=SimpleNamespace(
                chat=SimpleNamespace(id=-1001, type='supergroup'),
                message_thread_id=7,
                **topic_fields,
            ),
            from_user=SimpleNamespace(id=456),
        )
    )

    event = interaction_event_from_update(
        update,
        {'callback_token': 'callback-token', 'action_ref': 1},
    )

    assert isinstance(event, platform_events.InteractionCallbackEvent)
    assert event.callback_token == 'callback-token'
    assert event.raw_submission['action_ref'] == 1
    assert event.actor_id == '456'
    assert event.target_type == 'group'
    assert event.target_id == expected_target


@pytest.mark.asyncio
async def test_telegram_interaction_callback_answers_and_dispatches_once():
    adapter = make_adapter()
    listener = AsyncMock()
    adapter.register_listener(platform_events.EBAEvent, listener)
    query = SimpleNamespace(
        data='lbi:callback-token:a:0',
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=123, type='private'),
            message_thread_id=None,
        ),
        from_user=SimpleNamespace(id=456),
    )
    update = SimpleNamespace(
        message=None,
        edited_message=None,
        chat_member=None,
        my_chat_member=None,
        callback_query=query,
        message_reaction=None,
    )
    callback_handler = next(
        handler for handler in adapter.application.handlers[0] if isinstance(handler, CallbackQueryHandler)
    )

    await callback_handler.callback(update, None)

    query.answer.assert_awaited_once_with()
    query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)
    listener.assert_awaited_once()
    event = listener.await_args.args[0]
    assert isinstance(event, platform_events.InteractionCallbackEvent)
    assert event.raw_submission['action_ref'] == 0


@pytest.fixture(params=[LegacyTelegramAdapter, TelegramAdapter], ids=['legacy', 'omni'])
def group_adapter(request):
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=901)))
    return request.param.model_construct(bot=bot, config={}, msg_stream_id={}, seq=1, listeners={})


@pytest.fixture(
    params=[
        pytest.param((False, {}, None), id='ordinary-implicit'),
        pytest.param((False, {'is_topic_message': False}, None), id='ordinary-explicit'),
        pytest.param((True, {}, None), id='forum-general'),
        pytest.param((True, {'is_topic_message': True}, 7), id='forum-topic'),
    ]
)
async def group_reply(request, group_adapter):
    # Telegram also supplies the root message id for a reply outside a forum topic.
    forum, fields, expected_thread = request.param
    chat = {'id': -100123, 'type': 'supergroup', 'title': 'Group', 'is_forum': forum}
    root = base_message_payload(chat=chat, message_id=7)
    message = base_message_payload(chat=chat, message_thread_id=7, reply_to_message=root, **fields)
    update = make_update({'message': message})
    event = await group_adapter.event_converter.target2yiri(update, update.get_bot(), 'test_bot')
    if isinstance(event, platform_events.MessageReceivedEvent):
        event = event.to_legacy_event()
    return event, expected_thread


@pytest.mark.asyncio
async def test_telegram_group_reply_session_and_access(group_adapter, group_reply):
    event, thread = group_reply
    # RuntimeBot uses the group id unless the adapter selects a more specific session.
    launcher = group_adapter.get_launcher_id(event) or event.group.id
    policy = schema.neutral_policy()
    policy['trigger']['access-control'] = {'mode': 'whitelist', 'blacklist': [], 'whitelist': ['group_-100123']}
    runtime = MessagePolicyRuntime(SimpleNamespace(), policy)
    verdict = runtime.check_access('group', launcher, event.sender.id)

    # A group_<id> whitelist covers the group session and every #<thread> topic.
    assert verdict.allowed, verdict.console_notice
    assert launcher == (-100123 if thread is None else '-100123#7'), 'Telegram reply selected the wrong group session'


@pytest.mark.asyncio
async def test_telegram_group_reply_routing(group_adapter, group_reply):
    event, thread = group_reply
    chain = platform_message.MessageChain([platform_message.Plain(text='answer')])
    await group_adapter.reply_message(event, chain, quote_origin=True)
    await group_adapter.create_message_card('stream', event)

    reply, card = group_adapter.bot.send_message.await_args_list
    assert reply.kwargs['text'] == 'answer'
    assert reply.kwargs['reply_to_message_id'] == 10
    for call in (reply, card):
        assert call.kwargs['chat_id'] == -100123
        if thread is None:
            assert 'message_thread_id' not in call.kwargs
        else:
            assert call.kwargs['message_thread_id'] == thread


@pytest.mark.asyncio
@pytest.mark.parametrize('group', [False, True])
@pytest.mark.parametrize('is_topic', [True, False, None])
async def test_telegram_converter_distinguishes_topics_from_ordinary_replies(group, is_topic):
    chat = {'id': -100123, 'type': 'supergroup', 'title': 'Group'} if group else {'id': 123, 'type': 'private'}
    reply = base_message_payload(chat=chat, message_id=7)
    message = base_message_payload(chat=chat, message_thread_id=7, reply_to_message=reply)
    if is_topic is not None:
        message['is_topic_message'] = is_topic
    update = make_update({'message': message})
    event = await TelegramEventConverter.target2yiri(update, make_adapter().bot, 'test_bot')
    assert event.thread_id == ('7' if is_topic else None)
    assert event.chat_id == chat['id']


@pytest.mark.asyncio
async def test_telegram_converter_maps_message_and_edited_message_events():
    update = make_update(
        {
            'message': base_message_payload(
                text='hello @test_bot', entities=[{'type': 'mention', 'offset': 6, 'length': 9}]
            )
        }
    )
    event = await TelegramEventConverter.target2yiri(update, make_adapter().bot, 'test_bot')

    assert isinstance(event, platform_events.MessageReceivedEvent)
    assert event.type == 'message.received'
    assert event.chat_type == platform_entities.ChatType.PRIVATE
    assert event.chat_id == 123
    assert event.thread_id is None
    assert event.sender.id == 456
    assert platform_message.At in event.message_chain
    assert isinstance(event.message_chain[0], platform_message.At)
    assert isinstance(event.message_chain[1], platform_message.Plain)
    assert event.message_chain[1].text == 'hello '

    group_chat = {'id': -100123, 'type': 'supergroup', 'title': 'Test Group'}
    edited_payload = base_message_payload(chat=group_chat, text='edited')
    edited_payload['edit_date'] = edited_payload['date'] + 1
    edited = make_update({'edited_message': edited_payload})
    edited_event = await TelegramEventConverter.target2yiri(edited, make_adapter().bot, 'test_bot')

    assert isinstance(edited_event, platform_events.MessageEditedEvent)
    assert edited_event.type == 'message.edited'
    assert edited_event.chat_type == platform_entities.ChatType.GROUP
    assert edited_event.group.name == 'Test Group'
    assert str(edited_event.new_content) == 'edited'


@pytest.mark.asyncio
async def test_telegram_legacy_group_converter_preserves_actor_identity():
    adapter = make_adapter()
    group_chat = {'id': -100123, 'type': 'supergroup', 'title': 'Test Group'}
    update = make_update({'message': base_message_payload(chat=group_chat)})

    event = await adapter.legacy_event_converter.target2yiri(update, adapter.bot, 'test_bot')

    assert isinstance(event, platform_events.GroupMessage)
    assert event.sender.id == 456
    assert event.sender.group.id == -100123


@pytest.mark.asyncio
async def test_telegram_converter_maps_non_message_updates():
    chat_member = make_update(
        {
            'chat_member': {
                'chat': {'id': -1001, 'type': 'supergroup', 'title': 'Group'},
                'from': {'id': 1, 'is_bot': False, 'first_name': 'Admin'},
                'date': int(datetime.datetime.now(datetime.UTC).timestamp()),
                'old_chat_member': {
                    'user': {'id': 2, 'is_bot': False, 'first_name': 'Member'},
                    'status': 'left',
                },
                'new_chat_member': {
                    'user': {'id': 2, 'is_bot': False, 'first_name': 'Member'},
                    'status': 'member',
                },
            }
        }
    )
    joined = await TelegramEventConverter.target2yiri(chat_member, make_adapter().bot, 'test_bot')
    assert isinstance(joined, platform_events.MemberJoinedEvent)
    assert joined.type == 'group.member_joined'

    callback = make_update(
        {
            'callback_query': {
                'id': 'cb-1',
                'from': {'id': 3, 'is_bot': False, 'first_name': 'Clicker'},
                'chat_instance': 'ci',
                'data': 'button-data',
                'message': base_message_payload(message_id=77),
            }
        }
    )
    callback_event = await TelegramEventConverter.target2yiri(callback, make_adapter().bot, 'test_bot')
    assert isinstance(callback_event, platform_events.PlatformSpecificEvent)
    assert callback_event.action == 'callback_query'
    assert callback_event.data['callback_query_id'] == 'cb-1'
    assert callback_event.data['data'] == 'button-data'

    reaction = make_update(
        {
            'message_reaction': {
                'chat': {'id': -1001, 'type': 'supergroup', 'title': 'Group'},
                'message_id': 77,
                'date': int(datetime.datetime.now(datetime.UTC).timestamp()),
                'user': {'id': 3, 'is_bot': False, 'first_name': 'Reactor'},
                'old_reaction': [],
                'new_reaction': [{'type': 'emoji', 'emoji': '👍'}],
            }
        }
    )
    adapter = make_adapter()
    reaction_handler = next(h for h in adapter.application.handlers[0] if isinstance(h, MessageReactionHandler))
    assert reaction_handler.check_update(reaction) is True
    reaction_event = await TelegramEventConverter.target2yiri(reaction, adapter.bot, 'test_bot')
    assert isinstance(reaction_event, platform_events.MessageReactionEvent)
    assert reaction_event.reaction == '👍'
    assert reaction_event.is_add is True


@pytest.mark.asyncio
async def test_telegram_converter_maps_bot_status_events():
    base_member = {
        'chat': {'id': -1001, 'type': 'supergroup', 'title': 'Group'},
        'from': {'id': 1, 'is_bot': False, 'first_name': 'Admin'},
        'date': int(datetime.datetime.now(datetime.UTC).timestamp()),
    }
    restricted_member = {
        'user': {'id': 999, 'is_bot': True, 'first_name': 'Bot'},
        'status': 'restricted',
        'is_member': True,
        'can_send_messages': False,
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
        'until_date': 0,
    }
    invited = make_update(
        {
            'my_chat_member': {
                **base_member,
                'old_chat_member': {
                    'user': {'id': 999, 'is_bot': True, 'first_name': 'Bot'},
                    'status': 'left',
                },
                'new_chat_member': {
                    'user': {'id': 999, 'is_bot': True, 'first_name': 'Bot'},
                    'status': 'member',
                },
            }
        }
    )
    invited_event = await TelegramEventConverter.target2yiri(invited, make_adapter().bot, 'test_bot')
    assert isinstance(invited_event, platform_events.BotInvitedToGroupEvent)

    muted = make_update(
        {
            'my_chat_member': {
                **base_member,
                'old_chat_member': {
                    'user': {'id': 999, 'is_bot': True, 'first_name': 'Bot'},
                    'status': 'member',
                },
                'new_chat_member': {
                    **restricted_member,
                },
            }
        }
    )
    muted_event = await TelegramEventConverter.target2yiri(muted, make_adapter().bot, 'test_bot')
    assert isinstance(muted_event, platform_events.BotMutedEvent)
    assert muted_event.duration is None

    unmuted = make_update(
        {
            'my_chat_member': {
                **base_member,
                'old_chat_member': {
                    **restricted_member,
                },
                'new_chat_member': {
                    'user': {'id': 999, 'is_bot': True, 'first_name': 'Bot'},
                    'status': 'member',
                },
            }
        }
    )
    unmuted_event = await TelegramEventConverter.target2yiri(unmuted, make_adapter().bot, 'test_bot')
    assert isinstance(unmuted_event, platform_events.BotUnmutedEvent)

    partial_unmute = make_update(
        {
            'my_chat_member': {
                **base_member,
                'old_chat_member': restricted_member,
                'new_chat_member': {**restricted_member, 'can_send_messages': True},
            }
        }
    )
    partial_event = await TelegramEventConverter.target2yiri(partial_unmute, make_adapter().bot, 'test_bot')
    assert isinstance(partial_event, platform_events.BotUnmutedEvent)

    removed = make_update(
        {
            'my_chat_member': {
                **base_member,
                'old_chat_member': restricted_member,
                'new_chat_member': {'user': restricted_member['user'], 'status': 'kicked', 'until_date': 0},
            }
        }
    )
    removed_event = await TelegramEventConverter.target2yiri(removed, make_adapter().bot, 'test_bot')
    assert isinstance(removed_event, platform_events.BotRemovedFromGroupEvent)


@pytest.mark.asyncio
async def test_telegram_reply_message_sends_text_image_and_file_components():
    adapter = make_adapter()
    bot = SimpleNamespace(
        send_message=AsyncMock(),
        send_photo=AsyncMock(),
        send_document=AsyncMock(),
        send_voice=AsyncMock(),
    )
    object.__setattr__(adapter, 'bot', bot)
    update = make_update({'message': base_message_payload(message_id=88)})

    message_source = platform_events.MessageReceivedEvent(
        message_id=88,
        source_platform_object=update,
    )
    await adapter.reply_message(
        message_source,
        platform_message.MessageChain(
            [
                platform_message.Plain(text='reply text'),
                platform_message.Image(
                    base64='data:image/png;base64,' + base64.b64encode(b'image-bytes').decode('utf-8')
                ),
                platform_message.File(
                    name='test.txt',
                    size=4,
                    base64='data:text/plain;base64,' + base64.b64encode(b'test').decode('utf-8'),
                ),
                platform_message.Voice(
                    base64='data:audio/ogg;base64,' + base64.b64encode(b'OggS-voice').decode('utf-8'),
                    length=5,
                ),
            ]
        ),
        quote_origin=True,
    )

    bot.send_message.assert_awaited_once()
    bot.send_photo.assert_awaited_once()
    bot.send_document.assert_awaited_once()
    bot.send_voice.assert_awaited_once()
    assert bot.send_message.await_args.kwargs['reply_to_message_id'] == 88
    assert bot.send_photo.await_args.kwargs['reply_to_message_id'] == 88
    assert bot.send_photo.await_args.kwargs['photo'].input_file_content == b'image-bytes'
    assert bot.send_document.await_args.kwargs['document'].filename == 'test.txt'
    assert bot.send_document.await_args.kwargs['document'].input_file_content == b'test'
    assert bot.send_voice.await_args.kwargs['reply_to_message_id'] == 88
    assert bot.send_voice.await_args.kwargs['duration'] == 5
    assert bot.send_voice.await_args.kwargs['voice'].filename == 'voice.ogg'


@pytest.mark.asyncio
async def test_telegram_platform_apis_call_underlying_bot_methods():
    bot = SimpleNamespace(
        pin_chat_message=AsyncMock(),
        unpin_chat_message=AsyncMock(),
        unpin_all_chat_messages=AsyncMock(),
        get_chat_administrators=AsyncMock(
            return_value=[
                SimpleNamespace(
                    user=SimpleNamespace(id=1, username='admin', first_name='Admin'),
                    status='administrator',
                    custom_title='Boss',
                )
            ]
        ),
        set_chat_title=AsyncMock(),
        set_chat_description=AsyncMock(),
        get_chat_member_count=AsyncMock(return_value=3),
        send_chat_action=AsyncMock(),
        create_chat_invite_link=AsyncMock(
            return_value=SimpleNamespace(
                invite_link='https://t.me/+abc',
                name='invite',
                is_primary=False,
                is_revoked=False,
            )
        ),
        answer_callback_query=AsyncMock(),
    )

    assert await PLATFORM_API_MAP['pin_message'](bot, {'chat_id': 1, 'message_id': 2}) == {'ok': True}
    assert await PLATFORM_API_MAP['unpin_message'](bot, {'chat_id': 1, 'message_id': 2}) == {'ok': True}
    assert await PLATFORM_API_MAP['unpin_all_messages'](bot, {'chat_id': 1}) == {'ok': True}
    admins = await PLATFORM_API_MAP['get_chat_administrators'](bot, {'chat_id': 1})
    assert admins['administrators'][0]['user_id'] == 1
    assert await PLATFORM_API_MAP['set_chat_title'](bot, {'chat_id': 1, 'title': 'New'}) == {'ok': True}
    assert await PLATFORM_API_MAP['set_chat_description'](bot, {'chat_id': 1, 'description': 'Desc'}) == {'ok': True}
    assert await PLATFORM_API_MAP['get_chat_member_count'](bot, {'chat_id': 1}) == {'count': 3}
    assert await PLATFORM_API_MAP['send_chat_action'](bot, {'chat_id': 1, 'action': 'typing'}) == {'ok': True}
    invite = await PLATFORM_API_MAP['create_chat_invite_link'](bot, {'chat_id': 1, 'name': 'invite'})
    assert invite['invite_link'] == 'https://t.me/+abc'
    assert await PLATFORM_API_MAP['answer_callback_query'](bot, {'callback_query_id': 'cb'}) == {'ok': True}

    bot.pin_chat_message.assert_awaited_once_with(chat_id=1, message_id=2, disable_notification=False)
    bot.unpin_chat_message.assert_awaited_once_with(chat_id=1, message_id=2)
    bot.unpin_all_chat_messages.assert_awaited_once_with(chat_id=1)
    bot.get_chat_administrators.assert_awaited_once_with(chat_id=1)
    bot.set_chat_title.assert_awaited_once_with(chat_id=1, title='New')
    bot.set_chat_description.assert_awaited_once_with(chat_id=1, description='Desc')
    bot.get_chat_member_count.assert_awaited_once_with(chat_id=1)
    bot.send_chat_action.assert_awaited_once_with(chat_id=1, action='typing')
    bot.create_chat_invite_link.assert_awaited_once_with(chat_id=1, name='invite', expire_date=None, member_limit=None)
    bot.answer_callback_query.assert_awaited_once_with(callback_query_id='cb', text=None, show_alert=False, url=None)


@pytest.mark.asyncio
async def test_telegram_unmute_member_uses_current_chat_permissions_fields():
    adapter = make_adapter()
    bot = SimpleNamespace(restrict_chat_member=AsyncMock())
    object.__setattr__(adapter, 'bot', bot)

    await adapter.unmute_member(group_id=-1001, user_id=123)

    permissions = bot.restrict_chat_member.await_args.kwargs['permissions']
    assert permissions.can_send_messages is True
    assert permissions.can_send_photos is True
    assert permissions.can_send_documents is True


def test_runtime_bot_maps_telegram_eba_events_to_plugin_events():
    group = platform_entities.UserGroup(id='group-1', name='Group')
    user = platform_entities.User(id='user-1', nickname='User')

    cases = [
        (
            platform_events.MessageReceivedEvent(
                message_id='msg',
                message_chain=platform_message.MessageChain([platform_message.Plain(text='hi')]),
                sender=user,
                chat_id='user-1',
            ),
            plugin_events.MessageReceived,
        ),
        (
            platform_events.MessageReactionEvent(message_id='msg', user=user, reaction='👍'),
            plugin_events.MessageReactionReceived,
        ),
        (
            platform_events.MemberJoinedEvent(group=group, member=user),
            plugin_events.GroupMemberJoined,
        ),
        (
            platform_events.BotUnmutedEvent(group=group, operator=user),
            plugin_events.BotUnmuted,
        ),
        (
            platform_events.PlatformSpecificEvent(adapter_name='telegram', action='callback_query', data={'data': 'x'}),
            plugin_events.PlatformSpecificEventReceived,
        ),
    ]

    for platform_event, plugin_event_type in cases:
        plugin_event = RuntimeBot._eba_event_to_plugin_event(platform_event)
        assert isinstance(plugin_event, plugin_event_type)
        assert plugin_event.model_dump()['event_name'] == plugin_event_type.__name__


@pytest.mark.asyncio
@pytest.mark.parametrize('with_text', [True, False])
async def test_stream_completion_delivers_attachments_once(with_text):
    adapter = make_adapter()
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=900)),
        edit_message_text=AsyncMock(),
        send_photo=AsyncMock(return_value=SimpleNamespace(message_id=901)),
        send_document=AsyncMock(return_value=SimpleNamespace(message_id=902)),
        send_voice=AsyncMock(return_value=SimpleNamespace(message_id=903)),
    )
    object.__setattr__(adapter, 'bot', bot)
    adapter.msg_stream_id['stream'] = ('message', 999, True)
    source = platform_events.MessageReceivedEvent(
        message_id=88, source_platform_object=make_update({'message': base_message_payload(message_id=88)})
    )
    parts = [platform_message.Plain(text='done')] if with_text else []
    parts.extend(
        [
            platform_message.Image(base64='data:image/png;base64,' + base64.b64encode(b'image').decode()),
            platform_message.File(
                name='result.txt', base64='data:text/plain;base64,' + base64.b64encode(b'result').decode()
            ),
            platform_message.Voice(
                base64='data:audio/ogg;base64,' + base64.b64encode(b'OggS-voice').decode(),
                length=3,
            ),
        ]
    )
    chunk = SimpleNamespace(resp_message_id='stream', msg_sequence=2, tool_calls=None)
    chain = platform_message.MessageChain(parts)
    await adapter.reply_message_chunk(source, chunk, chain, is_final=False)
    bot.send_photo.assert_not_awaited()
    bot.send_document.assert_not_awaited()
    bot.send_voice.assert_not_awaited()
    await adapter.reply_message_chunk(source, chunk, chain, quote_origin=True, is_final=True)
    await adapter.reply_message_chunk(source, chunk, chain, quote_origin=True, is_final=True)
    bot.send_photo.assert_awaited_once()
    bot.send_document.assert_awaited_once()
    bot.send_voice.assert_awaited_once()
    assert bot.send_document.await_args.kwargs['document'].filename == 'result.txt'
    assert bot.send_photo.await_args.kwargs['reply_to_message_id'] == 88
    assert bot.send_voice.await_args.kwargs['reply_to_message_id'] == 88
    assert bot.send_voice.await_args.kwargs['duration'] == 3
    assert 'stream' not in adapter.msg_stream_id


@pytest.mark.asyncio
async def test_stream_final_edit_ignores_message_not_modified():
    adapter = make_adapter()
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=900)),
        edit_message_text=AsyncMock(
            side_effect=telegram.error.BadRequest(
                'Message is not modified: specified new message content and reply markup are exactly '
                'the same as a current content and reply markup of the message'
            )
        ),
    )
    object.__setattr__(adapter, 'bot', bot)
    adapter.msg_stream_id['stream'] = ('message', 999, True)
    source = platform_events.MessageReceivedEvent(
        message_id=88, source_platform_object=make_update({'message': base_message_payload(message_id=88)})
    )
    chunk = SimpleNamespace(resp_message_id='stream', msg_sequence=2, tool_calls=None)
    chain = platform_message.MessageChain([platform_message.Plain(text='same answer')])

    await adapter.reply_message_chunk(source, chunk, chain, is_final=True)

    bot.edit_message_text.assert_awaited_once()
    assert 'stream' not in adapter.msg_stream_id


@pytest.mark.asyncio
async def test_stream_edit_still_raises_other_bad_requests():
    adapter = make_adapter()
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=900)),
        edit_message_text=AsyncMock(side_effect=telegram.error.BadRequest('Message to edit not found')),
    )
    object.__setattr__(adapter, 'bot', bot)
    adapter.msg_stream_id['stream'] = ('message', 999, True)
    source = platform_events.MessageReceivedEvent(
        message_id=88, source_platform_object=make_update({'message': base_message_payload(message_id=88)})
    )
    chunk = SimpleNamespace(resp_message_id='stream', msg_sequence=2, tool_calls=None)
    chain = platform_message.MessageChain([platform_message.Plain(text='answer')])

    with pytest.raises(telegram.error.BadRequest, match='not found'):
        await adapter.reply_message_chunk(source, chunk, chain, is_final=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [False, True])
async def test_telegram_send_returns_message_result(reply):
    adapter = make_adapter()
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=901)))
    object.__setattr__(adapter, 'bot', bot)
    chain = platform_message.MessageChain([platform_message.Plain(text='hello')])
    if reply:
        source = platform_events.MessageReceivedEvent(
            message_id=88, source_platform_object=make_update({'message': base_message_payload(message_id=88)})
        )
        result = await adapter.reply_message(source, chain, quote_origin=True)
        assert bot.send_message.await_args.kwargs['reply_to_message_id'] == 88
    else:
        result = await adapter.send_message('group', '-100123#7', chain)
        assert bot.send_message.await_args.kwargs['message_thread_id'] == 7
    assert isinstance(result, platform_events.MessageResult)
    assert result.message_id == 901
    assert result.raw == {'message_ids': [901]}


@pytest.mark.asyncio
@pytest.mark.parametrize('quote', [None, False, True])
@pytest.mark.parametrize('topic', [None, 7])
async def test_telegram_recovered_reply_preserves_target_quote_and_file(quote, topic):
    adapter = make_adapter()
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=901)),
        send_document=AsyncMock(return_value=SimpleNamespace(message_id=902)),
    )
    object.__setattr__(adapter, 'bot', bot)
    target_id = '-100123' + (f'#{topic}' if topic else '')
    context = {'delivery': {'reply_target': {'target_type': 'group', 'target_id': target_id, 'message_id': '88'}}}
    if quote is not None:
        context['quote_origin'] = quote
    chain = platform_message.MessageChain(
        [
            platform_message.Plain(text='recovered'),
            platform_message.File(name='result.txt', base64=base64.b64encode(b'evidence').decode()),
        ]
    )
    result = await adapter.reply_to_event(context=context, target_type='group', target_id=target_id, message=chain)
    for call in (bot.send_message.await_args, bot.send_document.await_args):
        assert call.kwargs['chat_id'] == -100123
        assert call.kwargs.get('message_thread_id') == topic
        assert call.kwargs.get('reply_to_message_id') == (88 if quote else None)
    assert bot.send_message.await_args.kwargs['text'] == 'recovered'
    document = bot.send_document.await_args.kwargs['document']
    assert document.filename == 'result.txt'
    assert document.input_file_content == b'evidence'
    assert result.message_id == 902


@pytest.mark.asyncio
async def test_telegram_recovered_quote_requires_original_message():
    adapter = make_adapter()
    bot = SimpleNamespace(send_message=AsyncMock())
    object.__setattr__(adapter, 'bot', bot)
    with pytest.raises(ValueError, match='message ID is required'):
        await adapter.reply_to_event(
            context={'quote_origin': True, 'delivery': {'reply_target': {'target_id': '-100123#7'}}},
            target_type='group',
            target_id='-100123#7',
            message=platform_message.MessageChain([platform_message.Plain(text='recovered')]),
        )
    bot.send_message.assert_not_awaited()


@pytest.mark.parametrize('until, expected', [(0, None), (1060, 60), (900, 0)])
def test_restriction_duration_uses_event_time(until, expected):
    from langbot.pkg.platform.adapters.telegram.event_converter import _restriction_duration

    assert (
        _restriction_duration(
            datetime.datetime.fromtimestamp(until, datetime.UTC),
            datetime.datetime.fromtimestamp(1000, datetime.UTC),
        )
        == expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('new_reaction', [[], [{'type': 'emoji', 'emoji': '❤'}]])
async def test_reaction_removal_keeps_removed_emoji(new_reaction):
    update = make_update(
        {
            'message_reaction': {
                'chat': {'id': -1001, 'type': 'supergroup', 'title': 'Group'},
                'message_id': 77,
                'date': 1000,
                'user': {'id': 3, 'is_bot': False, 'first_name': 'Reactor'},
                'old_reaction': [{'type': 'emoji', 'emoji': '👍'}, *new_reaction],
                'new_reaction': new_reaction,
            }
        }
    )
    event = await TelegramEventConverter.target2yiri(update, make_adapter().bot, 'test_bot')
    assert event.reaction == '👍'
    assert event.is_add is False


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [False, True])
async def test_rejected_photo_falls_back_without_resending_other_attachments(reply):
    adapter = make_adapter()
    bot = SimpleNamespace(
        send_photo=AsyncMock(side_effect=telegram.error.BadRequest('Image_process_failed')),
        send_document=AsyncMock(return_value=SimpleNamespace(message_id=902)),
    )
    object.__setattr__(adapter, 'bot', bot)
    chain = platform_message.MessageChain(
        [
            platform_message.File(name='result.txt', base64='data:text/plain;base64,cmVzdWx0'),
            platform_message.Image(base64='data:image/png;base64,aW1hZ2U='),
        ]
    )
    if reply:
        source = platform_events.MessageReceivedEvent(
            message_id=88, source_platform_object=make_update({'message': base_message_payload(message_id=88)})
        )
        result = await adapter.reply_message(source, chain, quote_origin=True)
    else:
        result = await adapter.send_message('private', '123', chain)
    assert result.message_id == 902
    assert bot.send_document.await_count == 2
    assert [call.kwargs['document'].filename for call in bot.send_document.await_args_list] == ['result.txt', 'image']
    assert bot.send_document.await_args.kwargs['document'].input_file_content == b'image'
    if reply:
        assert bot.send_document.await_args.kwargs['reply_to_message_id'] == 88


@pytest.mark.asyncio
@pytest.mark.parametrize('tool_calls', [None, []])
@pytest.mark.parametrize('visible', [False, True])
async def test_attachment_only_completion_closes_stream(tool_calls, visible):
    adapter = make_adapter()
    object.__setattr__(
        adapter,
        'bot',
        SimpleNamespace(
            send_document=AsyncMock(return_value=SimpleNamespace(message_id=902)),
            delete_message=AsyncMock(),
        ),
    )
    adapter.msg_stream_id['stream'] = ('message', 999, visible)
    source = platform_events.MessageReceivedEvent(
        message_id=88, source_platform_object=make_update({'message': base_message_payload(message_id=88)})
    )
    await adapter.reply_message_chunk(
        source,
        SimpleNamespace(resp_message_id='stream', msg_sequence=1, tool_calls=tool_calls),
        platform_message.MessageChain(
            [platform_message.File(name='result.txt', base64='data:text/plain;base64,cmVzdWx0')]
        ),
        is_final=True,
    )
    adapter.bot.send_document.assert_awaited_once()
    if visible:
        adapter.bot.delete_message.assert_not_awaited()
    else:
        adapter.bot.delete_message.assert_awaited_once_with(chat_id=123, message_id=999)
    assert 'stream' not in adapter.msg_stream_id


class _LimitedBot:
    """Reject texts over the sendMessage limit with the error Telegram returns."""

    def __init__(self):
        self.sent = []

    async def send_message(self, **args):
        if len(args['text'].encode('utf-16-le')) // 2 > 4096:
            raise telegram.error.BadRequest('Message is too long')
        self.sent.append(args)
        return SimpleNamespace(message_id=len(self.sent))


@pytest.mark.asyncio
@pytest.mark.parametrize('unit', ['a line of text\n', 'x', '😀'])
async def test_text_over_the_telegram_limit_is_split_without_losing_content(unit):
    adapter = make_adapter()
    bot = _LimitedBot()
    object.__setattr__(adapter, 'bot', bot)
    text = unit * (9000 // len(unit))

    result = await adapter._send_to_target(
        '123', platform_message.MessageChain([platform_message.Plain(text=text)]), reply_to_message_id=7
    )

    assert ''.join(args['text'] for args in bot.sent) == text
    assert len(bot.sent) > 1
    assert [args.get('reply_to_message_id') for args in bot.sent] == [7] + [None] * (len(bot.sent) - 1)
    assert result.raw['message_ids'] == list(range(1, len(bot.sent) + 1))


@pytest.mark.asyncio
async def test_other_bad_requests_are_not_split():
    adapter = make_adapter()
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=telegram.error.BadRequest('Chat not found')))
    object.__setattr__(adapter, 'bot', bot)

    with pytest.raises(telegram.error.BadRequest, match='Chat not found'):
        await adapter._send_text({'chat_id': 1}, 'hello')
    bot.send_message.assert_awaited_once()


@pytest.mark.parametrize('delay,final,calls', [(2, True, 2), (1, False, 1), (61, True, 1), (25, True, 3), (1, True, 4)])
async def test_stream_edit_flood_control(monkeypatch, delay, final, calls):
    sleep = AsyncMock()
    monkeypatch.setattr('langbot.pkg.platform.adapters.telegram.adapter.asyncio.sleep', sleep)
    adapter = make_adapter()
    retry = telegram.error.RetryAfter(delay)
    edit = AsyncMock(side_effect=[retry, None] if delay == 2 else retry)
    bot = SimpleNamespace(edit_message_text=edit, send_message=AsyncMock())
    object.__setattr__(adapter, 'bot', bot)
    adapter.msg_stream_id['reply'] = ('message', 5, True)
    source = platform_events.MessageReceivedEvent(
        message_id=88, source_platform_object=make_update({'message': base_message_payload(message_id=88)})
    )
    chunk = SimpleNamespace(resp_message_id='reply', msg_sequence=1, tool_calls=None)
    chain = platform_message.MessageChain([platform_message.Plain(text='answer')])
    delivery = adapter.reply_message_chunk(source, chunk, chain, is_final=final)
    if final and delay != 2:
        with pytest.raises(telegram.error.RetryAfter):
            await delivery
    else:
        await delivery
        assert ('reply' in adapter.msg_stream_id) is not final
    assert edit.await_count == calls
    assert all(c.kwargs['message_id'] == 5 for c in edit.await_args_list)
    assert [c.args[0] for c in sleep.await_args_list] == [delay] * (calls - 1)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('with_file', [False, True])
@pytest.mark.parametrize(
    'texts, tool_calls',
    [
        pytest.param(['alpha', 'beta'], None, id='pair'),
        pytest.param(['alpha', 'beta', 'gamma'], None, id='triple'),
        pytest.param(['alpha', 'beta', 'gamma'], [], id='empty-tools'),
    ],
)
async def test_stream_preserves_text_parts_in_order(with_file, texts, tool_calls):
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=900)),
        edit_message_text=AsyncMock(),
        send_document=AsyncMock(return_value=SimpleNamespace(message_id=901)),
    )
    adapter = TelegramAdapter.model_construct(bot=bot, config={'enable-stream-reply': True}, msg_stream_id={})
    source = platform_events.MessageReceivedEvent(
        message_id=88, source_platform_object=make_update({'message': base_message_payload(message_id=88)})
    )
    parts = [platform_message.Plain(text=text) for text in texts]
    if with_file:
        parts.insert(1, platform_message.File(name='report.txt', base64='b2s='))
    chain = platform_message.MessageChain(parts)
    await adapter.reply_message(source, chain)
    expected = [call.kwargs['text'] for call in bot.send_message.await_args_list]
    assert expected == texts

    await adapter.create_message_card('stream', source)
    bot.send_message.reset_mock()
    bot.send_document.reset_mock()
    chunk = SimpleNamespace(resp_message_id='stream', msg_sequence=1, tool_calls=tool_calls)
    await adapter.reply_message_chunk(source, chunk, chain, is_final=False)
    bot.send_message.assert_not_awaited()
    bot.send_document.assert_not_awaited()
    await adapter.reply_message_chunk(source, chunk, chain, quote_origin=True, is_final=True)

    # Plain-text mode must apply to edits as well as subsequent sends.
    assert 'parse_mode' not in bot.edit_message_text.await_args.kwargs
    assert all('parse_mode' not in call.kwargs for call in bot.send_message.await_args_list)
    following = [call.kwargs['text'] for call in bot.send_message.await_args_list]
    assert [bot.edit_message_text.await_args.kwargs['text'], *following] == expected, 'stream changed the text sequence'
    assert all(call.kwargs['reply_to_message_id'] == 88 for call in bot.send_message.await_args_list)
    assert bot.send_document.await_count == int(with_file)
    assert 'stream' not in adapter.msg_stream_id


@pytest.mark.asyncio
@pytest.mark.parametrize('visible', [False, True], ids=['placeholder', 'visible'])
async def test_telegram_stream_keeps_visible_updates_on_empty_completion(visible):
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=900)),
        edit_message_text=AsyncMock(),
        delete_message=AsyncMock(),
    )
    adapter = TelegramAdapter.model_construct(bot=bot, config={'enable-stream-reply': True}, msg_stream_id={})
    source = platform_events.MessageReceivedEvent(
        message_id=88, source_platform_object=make_update({'message': base_message_payload(message_id=88)})
    )
    await adapter.create_message_card('stream', source)
    if visible:
        update = SimpleNamespace(resp_message_id='stream', msg_sequence=1, tool_calls=None)
        await adapter.reply_message_chunk(
            source, update, platform_message.MessageChain([platform_message.Plain(text='answer')])
        )
        bot.edit_message_text.assert_awaited_once()

    final = SimpleNamespace(resp_message_id='stream', msg_sequence=2, tool_calls=None)
    await adapter.reply_message_chunk(source, final, platform_message.MessageChain([]), is_final=True)

    bot.send_message.assert_awaited_once()
    if visible:
        bot.edit_message_text.assert_awaited_once_with(chat_id=123, message_id=900, text='answer')
        bot.delete_message.assert_not_awaited()
    else:
        bot.edit_message_text.assert_not_awaited()
        bot.delete_message.assert_awaited_once_with(chat_id=123, message_id=900)
    assert 'stream' not in adapter.msg_stream_id


@pytest.mark.asyncio
async def test_telegram_failed_placeholder_does_not_resend_on_late_chunk():
    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=telegram.error.BadRequest('Chat not found')),
        edit_message_text=AsyncMock(),
    )
    adapter = TelegramAdapter.model_construct(bot=bot, config={'enable-stream-reply': True}, msg_stream_id={})
    source = platform_events.MessageReceivedEvent(
        message_id=88, source_platform_object=make_update({'message': base_message_payload(message_id=88)})
    )

    with pytest.raises(telegram.error.BadRequest, match='Chat not found'):
        await adapter.create_message_card('stream', source)
    assert 'stream' not in adapter.msg_stream_id

    final = SimpleNamespace(resp_message_id='stream', msg_sequence=1, tool_calls=None)
    chain = platform_message.MessageChain([platform_message.Plain(text='answer')])
    await adapter.reply_message_chunk(source, final, chain, is_final=True)

    bot.send_message.assert_awaited_once_with(chat_id=123, text='Thinking...')
    bot.edit_message_text.assert_not_awaited()
