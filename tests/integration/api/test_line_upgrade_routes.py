import asyncio

import pytest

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


async def _receive_group_message(ap, client, bot_uuid, turn):
    runtime = await ap.platform_mgr.get_bot_by_uuid(context(), bot_uuid)
    webhook_event_id = f'01HWEBHOOK-{turn}'
    body = webhook_body(
        {
            **message_event(
                text=turn,
                source=GROUP,
                message={'type': 'text', 'id': f'msg-{turn}', 'text': turn, 'quoteToken': 'synthetic-quote'},
            ),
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

    status, body = await management(
        client,
        'POST',
        BOTS,
        json={
            'name': 'Native LINE',
            'adapter': 'line-omni',
            'adapter_config': CONFIG,
            'enable': True,
            'event_bindings': routes,
            'command_settings': {'enabled': False},
        },
    )
    assert status == 200, body
    native_uuid = body['data']['uuid']
    native_route, native_data, _ = await _receive_group_message(ap, client, native_uuid, 'native')
    assert not (await stored_bot(engine, native_uuid))['line_legacy_upgraded']
    assert native_route == 'fallback-route'
    assert native_data['group']['name'] == GROUP['groupId']
    assert native_data['adapter_name'] == 'line-omni'
    assert native_data['message_id'] == 'msg-native'
    assert native_data['timestamp'] == 1730000000
