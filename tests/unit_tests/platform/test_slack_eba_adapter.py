from __future__ import annotations

import datetime
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from langbot.libs.slack_api.slackevent import SlackEvent
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.message_policy import schema as policy_schema
from langbot.pkg.message_policy.manager import MessagePolicyManager
from langbot.pkg.platform.adapters.slack.adapter import SlackAdapter
from langbot.pkg.platform.adapters.slack.errors import NotSupportedError
from langbot.pkg.platform.adapters.slack.event_converter import SlackEventConverter
from langbot.pkg.platform.adapters.slack.message_converter import SlackMessageConverter
from langbot.pkg.platform.adapters.slack.platform_api import PLATFORM_API_MAP
from langbot.pkg.platform.botmgr import RuntimeBot
from langbot.pkg.platform.sources.slack import SlackAdapter as LegacySlackAdapter
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from tests.factories import FakeApp


class DummyLogger(AbstractEventLogger):
    async def info(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def debug(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def warning(self, text, images=None, message_session_id=None, no_throw=True):
        pass

    async def error(self, text, images=None, message_session_id=None, no_throw=True):
        pass


class DummySlackWebClient:
    async def auth_test(self):
        return {'ok': True, 'user_id': 'B-1'}


class DummySlackClient:
    def __init__(self, *args, **kwargs):
        self.bot_token = kwargs['bot_token']
        self.signing_secret = kwargs['signing_secret']
        self.unified_mode = kwargs['unified_mode']
        self._message_handlers = {}
        self.client = DummySlackWebClient()
        self.sent = []
        self.handle_unified_webhook = AsyncMock(return_value='ok')

    def on_message(self, msg_type: str):
        def decorator(func):
            self._message_handlers.setdefault(msg_type, []).append(func)
            return func

        return decorator

    async def send_message_to_channel(self, text: str, channel_id: str):
        self.sent.append(('channel', channel_id, text))
        return {'ok': True, 'channel': channel_id, 'message': {'ts': '1.1'}}

    async def send_message_to_one(self, text: str, user_id: str):
        self.sent.append(('person', user_id, text))
        return {'ok': True, 'channel': user_id, 'message': {'ts': '1.2'}}


def manifest() -> dict:
    manifest_path = (
        pathlib.Path(__file__).parents[3]
        / 'src'
        / 'langbot'
        / 'pkg'
        / 'platform'
        / 'adapters'
        / 'slack'
        / 'manifest.yaml'
    )
    return yaml.safe_load(manifest_path.read_text())


def make_adapter() -> SlackAdapter:
    config = {
        'bot_token': 'xoxb-token',
        'signing_secret': 'signing-secret',
        'bot_user_id': 'B-1',
    }
    with patch('langbot.pkg.platform.adapters.slack.adapter.SlackClient', DummySlackClient):
        return SlackAdapter(config, DummyLogger())


def mention_targets(event) -> list[str]:
    return [part.target for part in event.message_chain if isinstance(part, platform_message.At)]


@pytest.mark.asyncio
@pytest.mark.parametrize('channel_type', ['channel', 'group'])
@pytest.mark.parametrize(
    'kinds,text,is_thread,mentioned',
    [
        (('message',), 'just chatting, no mention', True, False),
        (('message',), '<@OTHER> reply', True, False),
        (('message', 'app_mention'), '<@B-1> reply', True, True),
        (('app_mention', 'message'), '<@B-1> reply', True, True),
        (('app_mention',), 'hello', False, True),
    ],
)
async def test_channel_dispatch_preserves_actual_bot_mention(channel_type, kinds, text, is_thread, mentioned):
    adapter = SlackAdapter({'bot_token': 'test', 'signing_secret': 'test'}, DummyLogger())
    received = AsyncMock()
    legacy_received = AsyncMock()
    adapter.register_listener(platform_events.MessageReceivedEvent, received)
    adapter.register_listener(platform_events.GroupMessage, legacy_received)
    for kind in kinds:
        raw = {
            'type': kind,
            'channel_type': channel_type,
            'channel': 'C-1',
            'user': 'U-1',
            'ts': '1710003600.000100',
            'text': text,
        }
        if is_thread:
            raw.update(thread_ts='1710003600.000001', parent_user_id='B-1')
        await adapter.bot.handle_payload(
            {'event': raw, 'event_id': kind, 'authorizations': [{'is_bot': True, 'user_id': 'B-1'}]}
        )
    for listener in (received, legacy_received):
        listener.assert_awaited_once()
        event = listener.await_args.args[0]
        assert mention_targets(event) == (['B-1'] if mentioned else [])
        assert any(
            isinstance(part, platform_message.Plain) and part.text == text.removeprefix('<@B-1> ')
            for part in event.message_chain
        )
        quotes = [part for part in event.message_chain if isinstance(part, platform_message.Quote)]
        assert [quote.id for quote in quotes] == (['1710003600.000001'] if is_thread else [])
    assert received.await_args.args[0].message_id == '1710003600.000100'
    assert adapter.bot_account_id == 'B-1'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'text,expected',
    [
        ('<@B-1> is it everything a river should be?', 'is it everything a river should be?'),
        ('What is the hour of the pearl, <@B-1>?', 'What is the hour of the pearl, ?'),
        ('<@B-1> /help', '/help'),
        ('<@B-1> <@U-2> is looking into it', '<@U-2> is looking into it'),
        ('<@B-1>', ''),
    ],
)
async def test_channel_mention_passes_default_route_and_message_policy(text, expected):
    adapter = make_adapter()
    received = AsyncMock()
    adapter.register_listener(platform_events.MessageReceivedEvent, received)
    native = slack_event('channel')
    native['event']['text'] = text
    await adapter._handle_native_event(native)
    event = received.await_args.args[0]
    assert mention_targets(event) == [adapter.bot_account_id]
    assert RuntimeBot._command_text_from_event(event) == expected

    chats = SimpleNamespace(get_pipelines=AsyncMock(return_value=[{'uuid': 'chat-1'}]))
    routes = await BotService(SimpleNamespace(pipeline_service=chats))._build_default_event_bindings(None)
    route, _ = RuntimeBot._evaluate_eba_event_bindings(routes, event, event.type, bot_account_id=adapter.bot_account_id)
    assert route is routes[1]  # group chat: respond only when the bot is mentioned

    policy = await MessagePolicyManager(FakeApp()).compile(policy_schema.default_policy(), bot_uuid='bot-1')
    query = SimpleNamespace(message_chain=event.message_chain, adapter=adapter, variables={})
    assert await policy.match_group_rules(query)
    assert str(query.message_chain) == expected


@pytest.mark.asyncio
async def test_legacy_adapter_still_recognizes_its_mention():
    adapter = LegacySlackAdapter({'bot_token': 'test', 'signing_secret': 'test'}, DummyLogger())
    received = AsyncMock()
    adapter.register_listener(platform_events.GroupMessage, received)
    native = slack_event('channel')
    native['event']['text'] = '<@B-1> hello'
    await adapter.bot.handle_payload(native)
    event = received.await_args.args[0]
    assert mention_targets(event) == [adapter.bot_account_id]
    assert str(event.message_chain).endswith('<@B-1> hello')


@pytest.mark.asyncio
@pytest.mark.parametrize('with_file', [False, True])
async def test_send_message_returns_first_message_id(with_file):
    adapter = make_adapter()
    adapter.bot.client.files_upload_v2 = AsyncMock(return_value={'ok': True, 'files': [{'id': 'F-1'}]})
    components = [platform_message.Plain(text='root')]
    if with_file:
        components.append(platform_message.File(name='test.txt', base64='dGVzdA=='))
    result = await adapter.send_message('group', 'C-1', platform_message.MessageChain(components))
    assert result.message_id == '1.1'
    assert len(result.raw['responses']) == (2 if with_file else 1)
    assert adapter.bot.sent == [('channel', 'C-1', 'root')]


@pytest.mark.asyncio
@pytest.mark.parametrize('target_type,target_id,channel', [('group', 'C-1', 'C-1'), ('person', 'U-1', 'D-1')])
@pytest.mark.parametrize('with_file', [False, True])
async def test_send_message_quote_routes_text_and_files(target_type, target_id, channel, with_file):
    adapter = make_adapter()
    adapter.bot.client.chat_postMessage = AsyncMock(return_value={'ok': True, 'ts': '4.4'})
    adapter.bot.client.files_upload_v2 = AsyncMock(return_value={'ok': True, 'files': [{'id': 'F-1'}]})
    adapter.bot.client.conversations_open = AsyncMock(return_value={'ok': True, 'channel': {'id': 'D-1'}})
    components = [
        platform_message.Plain(text='reply'),
        platform_message.Quote(
            id='2.2', origin=platform_message.MessageChain([platform_message.Plain(text='quoted context')])
        ),
        platform_message.Quote(id='3.3', origin=platform_message.MessageChain([])),
    ]
    if with_file:
        components.append(platform_message.File(name='test.txt', base64='dGVzdA=='))
    result = await adapter.send_message(target_type, target_id, platform_message.MessageChain(components))
    assert result.message_id == '4.4'
    adapter.bot.client.chat_postMessage.assert_awaited_once_with(channel=channel, text='reply', thread_ts='2.2')
    if with_file:
        adapter.bot.client.files_upload_v2.assert_awaited_once_with(
            channel=channel, file=b'test', filename='test.txt', title='test.txt', thread_ts='2.2'
        )
    else:
        adapter.bot.client.files_upload_v2.assert_not_awaited()
    if target_type == 'person':
        adapter.bot.client.conversations_open.assert_awaited_once_with(users=['U-1'])
    else:
        adapter.bot.client.conversations_open.assert_not_awaited()
    assert adapter.bot.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize('source_thread,quote_origin', [(None, False), (None, True), ('2.2', False)])
@pytest.mark.parametrize('explicit_quote', [False, True])
async def test_reply_message_quote_takes_priority(source_thread, quote_origin, explicit_quote):
    adapter = make_adapter()
    adapter.bot.client.chat_postMessage = AsyncMock(return_value={'ok': True, 'ts': '4.4'})
    native = slack_event('channel')
    if source_thread:
        native['event']['thread_ts'] = source_thread
    source = await adapter.event_converter.target2yiri(native)
    components = [platform_message.Plain(text='reply')]
    if explicit_quote:
        components.append(platform_message.Quote(id='3.3', origin=platform_message.MessageChain([])))
    result = await adapter.reply_message(source, platform_message.MessageChain(components), quote_origin)
    expected_thread = '3.3' if explicit_quote else source_thread or (source.message_id if quote_origin else None)
    if expected_thread:
        adapter.bot.client.chat_postMessage.assert_awaited_once_with(
            channel='C-1', text='reply', thread_ts=expected_thread
        )
        assert result.message_id == '4.4'
    else:
        adapter.bot.client.chat_postMessage.assert_not_awaited()
        assert adapter.bot.sent == [('channel', 'C-1', 'reply')]


@pytest.mark.asyncio
@pytest.mark.parametrize('thread_ts', [None, '1710003600.000100', '1710003600.000001'])
async def test_inbound_thread_quote(thread_ts):
    native = slack_event('channel')
    if thread_ts:
        native['event']['thread_ts'] = thread_ts
    event = await SlackEventConverter().target2yiri(native)
    assert event.thread_id == thread_ts
    quotes = [part for part in event.message_chain if isinstance(part, platform_message.Quote)]
    if thread_ts and thread_ts != native.message_id:
        assert len(quotes) == 1
        assert quotes[0].id == thread_ts
        assert quotes[0].group_id == quotes[0].target_id == 'C-1'
        assert list(quotes[0].origin) == []
        assert event.message_chain[-1] is quotes[0]
    else:
        assert quotes == []


@pytest.mark.asyncio
@pytest.mark.parametrize('thread_ts', [None, '', '1710003600.000001'])
async def test_private_thread_metadata_preserves_runner_conversation(thread_ts):
    bot = object.__new__(RuntimeBot)
    bot.bot_entity = SimpleNamespace(uuid='slack-test')
    adapter = make_adapter()
    native = slack_event('im', channel_id='D-1')
    if thread_ts is not None:
        native['event']['thread_ts'] = thread_ts

    event = await adapter.event_converter.target2yiri(native)
    assert event.thread_id == (thread_ts or None)
    envelope = bot._eba_event_to_agent_envelope(event, adapter)
    assert envelope.data.get('thread_id') == event.thread_id
    assert envelope.conversation_id == 'person_U-1'
    assert envelope.thread_id is None


@pytest.mark.asyncio
async def test_thread_command_prefix_survives_removing_bot_mention():
    native = slack_event('channel', text='!help')
    native['event']['thread_ts'] = '1.0'
    chain = await SlackMessageConverter.target2yiri(native)
    assert [type(part) for part in chain] == [
        platform_message.Source,
        platform_message.At,
        platform_message.Plain,
        platform_message.Quote,
    ]
    without_mention = platform_message.MessageChain(
        [part for part in chain if not isinstance(part, platform_message.At)]
    )
    assert str(without_mention).strip().startswith('!help')


def slack_event(channel_type: str = 'im', **overrides) -> SlackEvent:
    text = overrides.get('text', 'hello')
    payload = {
        'event_id': overrides.get('event_id', 'evt-1'),
        'event': {
            'type': 'app_mention' if channel_type == 'channel' else 'message',
            'channel_type': channel_type,
            'user': overrides.get('user_id', 'U-1'),
            'channel': overrides.get('channel_id', 'C-1'),
            'ts': overrides.get('ts', '1710003600.000100'),
            'event_ts': overrides.get('ts', '1710003600.000100'),
            'blocks': [
                {
                    'type': 'rich_text',
                    'elements': [
                        {
                            'type': 'rich_text_section',
                            'elements': [
                                {'type': 'text', 'text': text},
                            ],
                        }
                    ],
                }
            ],
        },
    }
    if channel_type == 'im':
        payload['event']['blocks'] = [
            {
                'elements': [
                    {
                        'elements': [
                            {'type': 'text', 'text': text},
                        ]
                    }
                ]
            }
        ]
    if overrides.get('pic_url'):
        payload['event']['files'] = [{'url_private': overrides['pic_url']}]
    return SlackEvent(payload)


def test_slack_supported_events_match_manifest():
    assert make_adapter().get_supported_events() == manifest()['spec']['supported_events']


def test_slack_supported_apis_match_manifest():
    supported_apis = make_adapter().get_supported_apis()
    manifest_apis = manifest()['spec']['supported_apis']

    assert supported_apis == manifest_apis['required'] + manifest_apis['optional']


def test_slack_platform_api_map_matches_manifest():
    manifest_actions = {item['action'] for item in manifest()['spec']['platform_specific_apis']}

    assert set(PLATFORM_API_MAP) == manifest_actions
    assert manifest_actions == {'get_mode', 'auth_test'}


@pytest.mark.asyncio
async def test_slack_message_converter_maps_common_components_to_text():
    text = await SlackMessageConverter.yiri2target(
        platform_message.MessageChain(
            [
                platform_message.Source(id='msg-0', time=datetime.datetime.now()),
                platform_message.Plain(text='hi'),
                platform_message.At(target='U-2'),
                platform_message.AtAll(),
                platform_message.Image(url='https://example.test/a.png'),
                platform_message.File(name='a.txt'),
                platform_message.Quote(origin=platform_message.MessageChain([platform_message.Plain(text='quoted')])),
            ]
        )
    )

    assert text == 'hi\n<@U-2>\n<!channel>\nhttps://example.test/a.png\na.txt\nquoted'


@pytest.mark.asyncio
async def test_slack_event_converter_maps_private_group_and_platform_specific():
    private_event = await SlackEventConverter().target2yiri(slack_event('im'))
    group_event = await SlackEventConverter().target2yiri(slack_event('channel'))
    platform_event = await SlackEventConverter().target2yiri(slack_event('file_share'))

    assert isinstance(private_event, platform_events.MessageReceivedEvent)
    assert private_event.adapter_name == 'slack-omni'
    assert private_event.chat_type == platform_entities.ChatType.PRIVATE
    assert private_event.chat_id == 'U-1'
    assert str(private_event.message_chain) == 'hello'

    assert isinstance(group_event, platform_events.MessageReceivedEvent)
    assert group_event.chat_type == platform_entities.ChatType.GROUP
    assert group_event.chat_id == 'C-1'
    assert isinstance(group_event.message_chain[1], platform_message.At)

    assert isinstance(platform_event, platform_events.PlatformSpecificEvent)
    assert platform_event.action == 'slack.message'


@pytest.mark.asyncio
async def test_slack_adapter_dispatches_eba_and_legacy_and_caches_group_event():
    adapter = make_adapter()
    eba_calls: list[platform_events.Event] = []
    legacy_calls: list[platform_events.Event] = []

    async def eba_listener(event, adapter):
        eba_calls.append(event)

    async def legacy_listener(event, adapter):
        legacy_calls.append(event)

    adapter.register_listener(platform_events.MessageReceivedEvent, eba_listener)
    adapter.register_listener(platform_events.GroupMessage, legacy_listener)
    await adapter._handle_native_event(slack_event('channel'))

    assert len(eba_calls) == 1
    assert len(legacy_calls) == 1
    received = eba_calls[0]
    assert await adapter.get_message('group', 'C-1', '1710003600.000100') == received
    assert (await adapter.get_group_info('C-1')).id == 'C-1'
    assert (await adapter.get_group_member_info('C-1', 'U-1')).user.id == 'U-1'


@pytest.mark.asyncio
async def test_slack_send_reply_platform_api_and_unsupported():
    adapter = make_adapter()
    source_event = await SlackEventConverter().target2yiri(slack_event('im'))

    reply_result = await adapter.reply_message(
        source_event, platform_message.MessageChain([platform_message.Plain(text='reply')])
    )
    assert reply_result.message_id == '1.2'
    assert ('person', 'U-1', 'reply') in adapter.bot.sent

    await adapter.send_message(
        'group', 'C-1', platform_message.MessageChain([platform_message.Plain(text='hello channel')])
    )
    assert ('channel', 'C-1', 'hello channel') in adapter.bot.sent

    assert await adapter.call_platform_api('get_mode', {}) == {
        'webhook': True,
        'socket_mode': False,
        'bot_account_id': 'B-1',
    }
    assert await adapter.call_platform_api('auth_test', {}) == {'ok': True, 'user_id': 'B-1'}

    with pytest.raises(NotSupportedError):
        await adapter.call_platform_api('missing', {})
