"""Verify command replies across the real LINE upgrade and webhook endpoints."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from linebot.v3.messaging import MessagingApi

from langbot.pkg.storage.mgr import StorageMgr
from langbot.pkg.storage.providers import localstorage
from langbot_plugin.api.entities.builtin.command.context import CommandReturn
from tests.integration.api.test_line_in_place_upgrade import (
    BOTS,
    PERSON,
    SECRET,
    TOKEN,
    bot_detail,
    callback,
    context,
    create_line,
    line_stack,  # noqa: F401
    management,
    message_event,
    sign,
    upgrade,
    webhook_body,
    write_foundation,  # noqa: F401
    writes,  # noqa: F401
)


@pytest.mark.asyncio
async def test_upgraded_line_command_keeps_text_and_usable_image(line_stack, monkeypatch, tmp_path):  # noqa: F811
    _, ap, _, client, _ = line_stack
    monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path / 'storage'))
    ap.storage_mgr = StorageMgr(ap)
    ap.storage_mgr.storage_provider = localstorage.LocalStorageProvider(ap)
    plugin_id = 'synthetic/draw'
    hosted_image = 'https://files.example.test/drawing.png'
    inline_image = {'image_base64': 'data:image/png;base64,aW1hZ2U='}
    hosted_file = {'file_url': 'https://files.example.test/report.csv', 'file_name': 'report.csv'}
    outputs = {
        'draw inline': inline_image,
        'draw hosted': {'image_url': hosted_image, **inline_image},
        'draw file': hosted_file,
        'draw hosted file': {'image_url': hosted_image, **hosted_file},
        'draw text': {},
    }
    calls = []
    replies = []
    pushes = []

    async def execute_command(command, *, bound_plugins):
        assert bound_plugins == [plugin_id]
        calls.append(command)
        yield CommandReturn(text='Drawing ready', **outputs[command])

    ap.cmd_mgr = SimpleNamespace(
        is_admin=AsyncMock(return_value=False),
        build_context=AsyncMock(side_effect=lambda **data: data['command_text']),
        execute_command=execute_command,
    )
    ap.plugin_connector.list_commands = AsyncMock(
        return_value=[SimpleNamespace(owner=plugin_id, metadata=SimpleNamespace(name='draw'))]
    )

    def record_reply(messaging_api, request):
        assert messaging_api.api_client.configuration.access_token == TOKEN
        replies.append(
            (
                request.reply_token,
                [part.text if part.type == 'text' else part.original_content_url for part in request.messages],
            )
        )

    monkeypatch.setattr(MessagingApi, 'reply_message', record_reply)
    monkeypatch.setattr(MessagingApi, 'reply_message_with_http_info', record_reply)
    monkeypatch.setattr(MessagingApi, 'push_message', lambda _api, request: pushes.append(request))
    uuid = await create_line(client)
    status, body = await management(
        client,
        'PUT',
        f'{BOTS}/{uuid}',
        json={'command_settings': {'enabled': True, 'prefixes': ['/'], 'processors': [{'plugin_id': plugin_id}]}},
    )
    assert status == 200, body

    async def send_command(adapter_name, turn, command):
        runtime = await ap.platform_mgr.get_bot_by_uuid(context(), uuid)
        assert runtime.bot_entity.adapter == adapter_name
        payload = webhook_body(
            {
                **message_event(
                    source=PERSON,
                    reply_token=f'reply-{turn}',
                    message={'id': turn, 'type': 'text', 'text': f'/{command}', 'quoteToken': 'quote-id'},
                ),
                'webhookEventId': turn,
            }
        )
        assert await callback(client, f'/bots/{uuid}', payload, sign(payload, SECRET)) == 200
        tasks = getattr(runtime.adapter, 'background_tasks', getattr(runtime.adapter, '_background_tasks', ()))
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
        assert not ap.query_pool.queries

    await send_command('LINE', 'legacy', 'draw inline')
    await send_command('LINE', 'legacy-file', 'draw file')
    assert replies == [('reply-legacy', ['Drawing ready']), ('reply-legacy-file', ['Drawing ready'])]
    revision = (await bot_detail(client, uuid))['updated_at']
    status, body = await upgrade(client, uuid, revision)
    assert status == 200, body
    await send_command('line-omni', 'upgraded', 'draw inline')
    await send_command('line-omni', 'hosted', 'draw hosted')
    await send_command('line-omni', 'upgraded-file', 'draw file')
    await send_command('line-omni', 'upgraded-hosted-file', 'draw hosted file')
    await send_command('line-omni', 'upgraded-text', 'draw text')
    assert calls == [
        'draw inline',
        'draw file',
        'draw inline',
        'draw hosted',
        'draw file',
        'draw hosted file',
        'draw text',
    ]
    assert replies == [
        ('reply-legacy', ['Drawing ready']),
        ('reply-legacy-file', ['Drawing ready']),
        ('reply-upgraded', ['Drawing ready']),
        ('reply-hosted', ['Drawing ready', hosted_image]),
        ('reply-upgraded-file', ['Drawing ready']),
        ('reply-upgraded-hosted-file', ['Drawing ready', hosted_image]),
        ('reply-upgraded-text', ['Drawing ready']),
    ]
    assert not pushes
