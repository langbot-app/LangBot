import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from linebot.v3.messaging import MessagingApi

from langbot.pkg.message_policy.manager import ROUTE_VARIABLE
from tests.integration.api.test_application_foundation import context
from tests.integration.api.test_line_in_place_upgrade import (
    BOTS,
    CONFIG,
    GROUP,
    SECRET,
    bot_detail,
    callback,
    create_line,
    line_stack,  # noqa: F401
    management,
    message_event,
    sign,
    stored_bot,
    upgrade,
    webhook_body,
    write_foundation,  # noqa: F401
    writes,  # noqa: F401
)


async def _receive_group_message(ap, client, bot_uuid, turn, *, mention_is_self=None):
    runtime = await ap.platform_mgr.get_bot_by_uuid(context(), bot_uuid)
    webhook_event_id = f'01HWEBHOOK-{turn}'
    text = turn if mention_is_self is None else f'@Bot {turn}'
    content = {'type': 'text', 'id': f'msg-{turn}', 'text': text, 'quoteToken': 'synthetic-quote'}
    if mention_is_self is not None:
        content['mention'] = {
            'mentionees': [
                {'type': 'user', 'index': 0, 'length': 4, 'userId': 'U-mentioned', 'isSelf': mention_is_self}
            ]
        }
    body = webhook_body(
        {
            **message_event(text=text, source=GROUP, message=content),
            'webhookEventId': webhook_event_id,
        }
    )
    assert await callback(client, f'/bots/{bot_uuid}', body, sign(body, SECRET)) == 200
    tasks = getattr(runtime.adapter, 'background_tasks', getattr(runtime.adapter, '_background_tasks', ()))
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)

    (query,) = ap.query_pool.queries
    assert query.launcher_id == GROUP['groupId']
    event_data = next(
        log.metadata['event_data']
        for log in reversed(runtime.logger.logs)
        if log.metadata and log.metadata.get('kind') == 'adapter_event_received'
    )
    route_id = query.variables[ROUTE_VARIABLE]
    delivered_group_name = query.message_event.group.name
    await ap.query_pool.remove_query(query)
    return route_id, event_data, delivered_group_name


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('field', 'operator', 'value'),
    [
        ('group.name', 'eq', ''),
        ('adapter_name', 'eq', 'LINEAdapter'),
        ('message_id', 'starts_with', '01HWEBHOOK-'),
        ('timestamp', 'eq', 1730000000000),
    ],
)
async def test_upgraded_line_group_uses_legacy_route_values(line_stack, field, operator, value):  # noqa: F811
    _, ap, engine, client, _ = line_stack
    bot_uuid = await create_line(client)
    routes = (await stored_bot(engine, bot_uuid))['event_bindings']
    routes[0]['filters'].append({'field': field, 'operator': operator, 'value': value})
    status, body = await management(client, 'PUT', f'{BOTS}/{bot_uuid}', json={'event_bindings': routes})
    assert status == 200, body
    before = await stored_bot(engine, bot_uuid)
    assert not before['line_legacy_upgraded']
    before_route, _, _ = await _receive_group_message(ap, client, bot_uuid, 'before')
    assert before_route == 'group-route'

    detail = await bot_detail(client, bot_uuid)
    status, body = await upgrade(client, bot_uuid, detail['updated_at'])
    assert status == 200, body
    upgraded = await stored_bot(engine, bot_uuid)
    assert upgraded['line_legacy_upgraded']
    assert upgraded['event_bindings'] == before['event_bindings']
    route_id, preview_data, delivered_group_name = await _receive_group_message(ap, client, bot_uuid, 'after')
    assert route_id == 'group-route'
    assert delivered_group_name == GROUP['groupId']
    assert preview_data['group']['name'] == ''
    assert preview_data['adapter_name'] == 'LINEAdapter'
    assert preview_data['message_id'] == '01HWEBHOOK-after'
    assert preview_data['timestamp'] == 1730000000000

    status, body = await management(
        client,
        'POST',
        f'{BOTS}/{bot_uuid}/event-routes/dry-run',
        json={'event_type': 'message.received', 'payload': preview_data},
    )
    assert status == 200, body
    assert body['data']['matched_binding_id'] == 'group-route'

    native_uuid = await _create_native_line(client, routes, CONFIG)
    native_route, native_data, _ = await _receive_group_message(ap, client, native_uuid, 'native')
    assert not (await stored_bot(engine, native_uuid))['line_legacy_upgraded']
    assert native_route == 'fallback-route'
    assert native_data['group']['name'] == GROUP['groupId']
    assert native_data['adapter_name'] == 'line-omni'
    assert native_data['message_id'] == 'msg-native'
    assert native_data['timestamp'] == 1730000000


async def _create_native_line(client, routes, config):
    status, body = await management(
        client,
        'POST',
        BOTS,
        json={
            'name': 'Native LINE',
            'adapter': 'line-omni',
            'adapter_config': config,
            'enable': True,
            'event_bindings': routes,
            'command_settings': {'enabled': False},
        },
    )
    assert status == 200, body
    return body['data']['uuid']


async def _wait_for_line_startup(ap, bot_uuid):
    runtime = await ap.platform_mgr.get_bot_by_uuid(context(), bot_uuid)
    async with asyncio.timeout(5):
        while not any('adapter running' in log.text for log in runtime.logger.logs):
            await asyncio.sleep(0.01)
    return runtime.adapter.bot_account_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('saved_account_id', 'lookup_error', 'resolved_account_id'),
    [(None, True, ''), (None, False, 'U-discovered-bot'), ('U-saved-bot', False, 'U-saved-bot')],
)
async def test_upgrade_retains_signed_line_mention_route(
    line_stack,  # noqa: F811
    monkeypatch,
    saved_account_id,
    lookup_error,
    resolved_account_id,
):
    _, ap, engine, client, _ = line_stack
    config = {key: value for key, value in CONFIG.items() if key != 'bot_account_id'}
    if saved_account_id:
        config['bot_account_id'] = saved_account_id
    account_lookup = Mock(
        return_value=SimpleNamespace(user_id='U-discovered-bot'),
        side_effect=RuntimeError('synthetic LINE account lookup failure') if lookup_error else None,
    )
    monkeypatch.setattr(MessagingApi, 'get_bot_info', account_lookup)
    bot_uuid = await create_line(client, config=config)
    routes = (await stored_bot(engine, bot_uuid))['event_bindings']
    routes[0]['filters'].append({'field': 'is_at_bot', 'operator': 'eq', 'value': True})
    status, body = await management(client, 'PUT', f'{BOTS}/{bot_uuid}', json={'event_bindings': routes})
    assert status == 200, body
    before, _, _ = await _receive_group_message(ap, client, bot_uuid, 'before-mention', mention_is_self=True)
    assert before == 'group-route'

    detail = await bot_detail(client, bot_uuid)
    status, body = await upgrade(client, bot_uuid, detail['updated_at'])
    assert status == 200, body
    assert await _wait_for_line_startup(ap, bot_uuid) == resolved_account_id
    assert account_lookup.call_count == (0 if saved_account_id else 1)

    after, event_data, _ = await _receive_group_message(ap, client, bot_uuid, 'after-mention', mention_is_self=True)
    assert after == 'group-route'
    assert event_data['is_at_bot'] is True
    status, body = await management(
        client,
        'POST',
        f'{BOTS}/{bot_uuid}/event-routes/dry-run',
        json={'event_type': 'message.received', 'payload': event_data},
    )
    assert status == 200, body
    assert body['data']['matched_binding_id'] == 'group-route'
    assert next(component for component in event_data['message_chain'] if component['type'] == 'At')['target'] == (
        resolved_account_id
    )
    other, event_data, _ = await _receive_group_message(ap, client, bot_uuid, 'other-mention', mention_is_self=False)
    assert other == 'fallback-route'
    assert event_data['is_at_bot'] is False
    no_mention, _, _ = await _receive_group_message(ap, client, bot_uuid, 'no-mention')
    assert no_mention == 'fallback-route'

    if lookup_error:
        native_uuid = await _create_native_line(client, routes, config)
        assert await _wait_for_line_startup(ap, native_uuid) == ''
        native, _, _ = await _receive_group_message(ap, client, native_uuid, 'native-mention', mention_is_self=True)
        assert native == 'fallback-route'
