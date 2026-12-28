from unittest.mock import AsyncMock, call

import aiohttp
import pytest
from slack_sdk.errors import SlackApiError

from langbot.pkg.pipeline.command_text import command_name_from_chain
from langbot.pkg.platform.adapters.slack.message_converter import SlackMessageConverter

from tests.unit_tests.platform.test_slack_eba_adapter import make_adapter, slack_event
from langbot_plugin.api.entities.builtin.platform import events, message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'download_error',
    [
        pytest.param(None, id='lookup-denied'),
        pytest.param(ValueError('Slack media download failed (HTTP 403)'), id='download-denied'),
        pytest.param(aiohttp.ClientConnectionError(), id='download-disconnected'),
        pytest.param(TimeoutError(), id='download-timeout'),
    ],
)
async def test_slack_connect_file_stub_preserves_message_for_the_pipeline_and_eba(monkeypatch, download_error):
    adapter = make_adapter()
    resolved = 'https://files.slack.com/resolved'
    ordinary = 'https://files.slack.com/ok'
    responses = [(b'notes', 'text/plain')]
    expected = [call(ordinary, adapter.bot.bot_token)]
    if download_error is None:
        adapter.bot.client.files_info = AsyncMock(side_effect=SlackApiError('denied', {'error': 'access_denied'}))
    else:
        adapter.bot.client.files_info = AsyncMock(return_value={'ok': True, 'file': {'url_private': resolved}})
        responses.insert(0, download_error)
        expected.insert(0, call(resolved, adapter.bot.bot_token))
    event = slack_event('channel', text='Please review these notes')
    event['event']['files'] = [
        {'id': 'F-STUB', 'mode': 'file_access', 'file_access': 'check_file_info'},
        {'id': 'F-OK', 'name': 'ok.txt', 'url_private_download': ordinary},
    ]
    download = AsyncMock(side_effect=responses)
    monkeypatch.setattr('langbot.pkg.platform.adapters.slack.message_converter.download_media', download)
    pipeline = AsyncMock()
    eba = AsyncMock()
    adapter.register_listener(events.GroupMessage, pipeline)
    adapter.register_listener(events.MessageReceivedEvent, eba)
    await adapter._handle_native_event(event)
    for listener in (pipeline, eba):
        listener.assert_awaited_once()
        chain = listener.await_args.args[0].message_chain
        assert [part.text for part in chain if isinstance(part, message.Plain)] == [
            'Please review these notes',
            '\n[Slack Connect attachment unavailable]',
        ]
        assert [part.name for part in chain if isinstance(part, message.File)] == ['ok.txt']
        assert chain.get_first(message.File).base64 == 'bm90ZXM='
    adapter.bot.client.files_info.assert_awaited_once_with(file='F-STUB')
    assert download.await_args_list == expected
    legacy_chain = pipeline.await_args.args[0].message_chain
    legacy_chain.get_first(message.Plain).text = 'changed by listener'
    assert eba.await_args.args[0].message_chain.get_first(message.Plain).text == 'Please review these notes'


def file_share(text=''):
    event = slack_event('im', text=text, channel_id='D-1')
    event['event'].update(subtype='file_share', files=[{'id': 'F1', 'file_access': 'check_file_info'}])
    return event


@pytest.mark.asyncio
async def test_file_info_resolves_attachment_only_dm(monkeypatch):
    adapter = make_adapter()
    url = 'https://files.slack.com/resolved'
    adapter.bot.client.files_info = AsyncMock(
        return_value={'ok': True, 'file': {'id': 'F1', 'title': 'notes.txt', 'url_private': url}}
    )
    download = AsyncMock(return_value=(b'contents', 'text/plain'))
    monkeypatch.setattr('langbot.pkg.platform.adapters.slack.message_converter.download_media', download)
    listener = AsyncMock()
    adapter.register_listener(events.FriendMessage, listener)
    await adapter._handle_native_event(file_share())
    adapter.bot.client.files_info.assert_awaited_once_with(file='F1')
    download.assert_awaited_once_with(url, adapter.bot.bot_token)
    chain = listener.await_args.args[0].message_chain
    assert chain.get_first(message.File).name == 'notes.txt'
    assert chain.get_first(message.Plain) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('info', [{'ok': False, 'error': 'missing_scope'}, {'ok': True, 'file': {'id': 'F1'}}])
async def test_unavailable_stub_preserves_command_prefix(info, monkeypatch):
    adapter = make_adapter()
    adapter.bot.client.files_info = AsyncMock(return_value=info)
    download = AsyncMock()
    monkeypatch.setattr('langbot.pkg.platform.adapters.slack.message_converter.download_media', download)
    listener = AsyncMock()
    adapter.register_listener(events.FriendMessage, listener)
    await adapter._handle_native_event(file_share('!help'))
    chain = listener.await_args.args[0].message_chain
    adapter.bot.client.files_info.assert_awaited_once_with(file='F1')
    download.assert_not_awaited()
    assert chain.get_first(message.Plain).text == '!help'
    assert command_name_from_chain(chain, ['!']) == 'help'


@pytest.mark.asyncio
async def test_only_unavailable_stub_does_not_dispatch_a_message():
    adapter = make_adapter()
    adapter.bot.client.files_info = AsyncMock(side_effect=TimeoutError())
    pipeline, eba = AsyncMock(), AsyncMock()
    adapter.register_listener(events.FriendMessage, pipeline)
    adapter.register_listener(events.MessageReceivedEvent, eba)
    await adapter._handle_native_event(file_share())
    adapter.bot.client.files_info.assert_awaited_once_with(file='F1')
    pipeline.assert_not_awaited()
    eba.assert_not_awaited()


@pytest.mark.asyncio
async def test_edited_message_does_not_dispatch_a_new_message_or_append_a_note():
    adapter = make_adapter()
    adapter.bot.client.files_info = AsyncMock(return_value={'ok': True, 'file': {}})
    pipeline, edited = AsyncMock(), AsyncMock()
    adapter.register_listener(events.FriendMessage, pipeline)
    adapter.register_listener(events.MessageEditedEvent, edited)
    event = file_share()
    event['event'].update(
        subtype='message_changed', message={'text': 'corrected', 'ts': '1.1', 'files': event['event'].pop('files')}
    )
    await adapter._handle_native_event(event)
    adapter.bot.client.files_info.assert_awaited_once_with(file='F1')
    pipeline.assert_not_awaited()
    assert [part.text for part in edited.await_args.args[0].new_content if isinstance(part, message.Plain)] == [
        'corrected'
    ]


@pytest.mark.asyncio
async def test_ordinary_attachment_download_failure_still_propagates(monkeypatch):
    adapter = make_adapter()
    event = file_share('text')
    event['event']['files'] = [{'id': 'F1', 'url_private': 'https://files.slack.com/ordinary'}]
    download = AsyncMock(side_effect=ValueError('Slack media download failed (HTTP 403)'))
    monkeypatch.setattr('langbot.pkg.platform.adapters.slack.message_converter.download_media', download)
    with pytest.raises(ValueError, match='HTTP 403'):
        await SlackMessageConverter.target2yiri(event, adapter.bot.bot_token, client=adapter.bot.client)


@pytest.mark.asyncio
async def test_unrelated_missing_url_does_not_trigger_file_info():
    adapter = make_adapter()
    adapter.bot.client.files_info = AsyncMock()
    event = file_share('text')
    event['event']['files'] = [{'id': 'F1'}]
    with pytest.raises(ValueError, match='missing its download URL'):
        await SlackMessageConverter.target2yiri(event, adapter.bot.bot_token, client=adapter.bot.client)
    adapter.bot.client.files_info.assert_not_awaited()
