"""Exercise the Page, chat tools, schedule receipts and outbound delivery together."""

import json
from unittest.mock import AsyncMock

import pytest
from test_board import Client, complete_job, new_card, tool_client
from test_chat_tools import human

pytestmark = pytest.mark.asyncio


async def room(mode='multi', direct=False):
    client, call, team = await tool_client()
    plugin = client.page.plugin
    plugin.get_bots = AsyncMock(
        return_value=[
            dict(uuid=m['id'], name=m['name'], enable=True, adapter='demo', secret='private-token')
            for m in team['members']
        ]
    )
    plugin.send_message = AsyncMock()
    if direct:
        await client.call('collaboration', id=team['id'], collaboration='direct')
    routes = {
        m['id']: dict(bot=m['id'], group='room-' + m['id'], users=['peer-id'])
        for m in team['members']
        if mode == 'multi' or m['id'] == 'lead'
    }
    body = dict(id=team['id'], mode=mode, routes=routes, language='zh')
    visible = await client.call('room', **body)
    assert visible['teams'][0]['room_mode'] == mode
    assert 'room-lead' not in str(visible) and 'peer-id' not in str(visible)
    assert 'private-token' not in str(await plugin.handle('GET', '/bots', None))
    actor = human(bot='lead', room='room-lead')
    task = (await call('create_task', new_card(team), actor))['task']
    return client, call, actor, task, body


def messages(plugin):
    return [
        (a.kwargs['bot_uuid'], a.kwargs['target_id'], str(a.kwargs['message_chain']))
        for a in plugin.send_message.await_args_list
    ]


@pytest.mark.parametrize('mode', ['multi', 'single'])
async def test_role_delivery_review_and_restart(mode):
    c, call, actor, task, body = await room(mode)
    p = c.page.plugin
    await call('dispatch_task', dict(task=task, target='team', target_id='wrong'), actor)
    b = await c.call('sync')
    complete_job(c, b['cards'][0]['flow']['planner'], {'steps': [{'member': 'm1', 'task': 'PRIVATE'}]})
    b = await c.call('sync')
    complete_job(c, b['cards'][0]['flow']['steps'][0], 'SECRET')
    b = await c.call('sync')
    complete_job(c, b['cards'][0]['flow']['reviews'][0], {'decision': 'ready', 'summary': 'PRIVATE'})
    assert (await c.call('sync'))['cards'][0]['state'] == 'done'
    sent = messages(p)
    assert {bot for bot, _, _ in sent} == ({'lead', 'writer'} if mode == 'multi' else {'lead'})
    assert all(group == 'room-' + bot and task in line for bot, group, line in sent)
    assert 'SECRET' not in str(sent) and 'PRIVATE' not in str(sent)
    assert '已接单' in str(sent) and '正在复核' in str(sent) and '已完成' in sent[-1][-1]
    restarted = Client(c.host)
    restarted.page.plugin.send_message = AsyncMock()
    await restarted.call('sync')
    restarted.page.plugin.send_message.assert_not_awaited()


async def test_group_access_and_addressed_feedback():
    c, call, actor, task, body = await room()
    peer = human('peer-id', bot='writer', room='room-writer')
    note = dict(task=task, request_id='correction', text='Use anonymized samples')
    for other in [
        human('mallory', bot='writer', room='room-writer'),
        human('peer-id', bot='writer', room='other'),
        human('peer-id', bot='other', room='room-writer'),
    ]:
        with pytest.raises(ValueError):
            await call('comment_task', note, other)
    with pytest.raises(ValueError):
        await call('dispatch_task', dict(task=task, target='team'), peer)
    with pytest.raises(ValueError):
        await call('comment_task', dict(note, member='editor'), peer)
    for _ in range(2):
        assert set(await call('comment_task', note, peer)) == {'task', 'state', 'team'}
    assert 'brief' not in await call('get_task', dict(task=task), peer)
    assert 'title' not in (await call('list_tasks', {}, peer))['tasks'][0]
    await call('dispatch_task', dict(task=task, target='team'), actor)
    b = await c.call('sync')
    assert len(b['cards'][0]['comments']) == 1
    complete_job(
        c,
        b['cards'][0]['flow']['planner'],
        {'steps': [{'member': 'm1', 'task': 'Write'}, {'member': 'm2', 'task': 'Research'}]},
    )
    await c.call('sync')
    prompts = {r['action_spec']['agent_uuid']: r['action_spec']['prompt_template'] for r in c.host.tasks.values()}
    assert note['text'] in prompts['writer'] and note['text'] in prompts['lead']
    assert note['text'] not in prompts['editor']
    await c.call('room', id=body['id'], mode='off')
    with pytest.raises(ValueError):
        await call('get_task', dict(task=task), peer)
    sent = messages(c.page.plugin)
    c.host.finish(output='secret')
    await c.call('sync')
    assert sent == messages(c.page.plugin)


async def test_room_language_survives_reload_without_exposing_routes():
    c, _, _, _, body = await room()
    restarted = Client(c.host)
    team = (await restarted.call('board'))['teams'][0]
    assert team['room_language'] == 'zh'
    assert team['notice_language'] == 'en'
    assert '_room' not in team and 'room-lead' not in str(team) and 'peer-id' not in str(team)
    unbound = await restarted.call('room', id=body['id'], mode='off')
    assert 'room_language' not in unbound['teams'][0]


async def test_binding_validation_and_rotation():
    c, call, actor, task, body = await room()
    await c.call('board')
    for bot in ('lead', 'unknown'):
        invalid = json.loads(json.dumps(body))
        invalid['routes']['writer']['bot'] = bot
        await c.call('room', error=True, **invalid)
    await c.call('room', **body)
    with pytest.raises(ValueError):
        await call('get_task', dict(task=task), human('peer-id', bot='lead', room='room-lead'))
    await call('dispatch_task', dict(task=task, target='writer'), actor)
    c.host.finish()
    await c.call('sync')
    c.page.plugin.send_message.assert_not_awaited()


async def test_handoff_and_lost_ack_do_not_duplicate():
    c, call, actor, task, _ = await room(direct=True)
    await call('dispatch_task', dict(task=task, target='team'), actor)
    p = c.page.plugin
    p.send_message.side_effect = TimeoutError()
    b = await c.call('sync')
    assert b['cards'][0]['progress_errors'] == 1
    p.send_message.side_effect = None
    await c.call('sync')
    assert len(messages(p)) == 1
    complete_job(c, b['cards'][0]['flow']['planner'], {'steps': [{'member': 'm1', 'task': 'Write'}]})
    b = await c.call('sync')
    complete_job(c, b['cards'][0]['flow']['steps'][0], dict(output='draft', handoff=dict(member='m2', task='Review')))
    await c.call('sync')
    assert any(bot == 'editor' and '交接' in line for bot, _, line in messages(p))


async def test_single_bot_correction_applies_on_revision_only_to_recipient():
    c, call, actor, task, _ = await room('single')
    await call('dispatch_task', dict(task=task, target='team'), actor)
    b = await c.call('sync')
    complete_job(c, b['cards'][0]['flow']['planner'], {'steps': [{'member': 'm1', 'task': 'Write'}]})
    b = await c.call('sync')
    step = b['cards'][0]['flow']['steps'][0]
    await call('comment_task', dict(task=task, member='writer', text='Drop the appendix', request_id='x'), actor)
    complete_job(c, step, 'draft')
    b = await c.call('sync')
    complete_job(c, b['cards'][0]['flow']['reviews'][0], dict(decision='revise', step=1, summary='Update'))
    b = await c.call('sync')
    jobs = b['cards'][0]['flow']['steps'][0]['attempts']
    prompts = [c.host.tasks[j['schedule']]['action_spec']['prompt_template'] for j in jobs]
    assert len(prompts) == 2 and 'Drop the appendix' not in prompts[0] and 'Drop the appendix' in prompts[1]
    assert '正在返工' in messages(c.page.plugin)[-1][-1]


async def test_room_rejects_cross_adapter_and_non_group_never_broadcasts():
    c, call, actor, task, body = await room()
    await c.call('board')
    c.page.plugin.get_bots.return_value[0]['adapter'] = 'another'
    assert 'same adapter' in await c.call('room', error=True, **body)
    private = human(bot='lead', room='room-lead')
    private.launcher_type.value = 'person'
    private_task = await call('create_task', dict(title='private', brief='not shared', request_id='dm'), private)
    await call('dispatch_task', dict(task=private_task['task'], target='writer'), private)
    c.host.finish()
    await c.call('sync')
    c.page.plugin.send_message.assert_not_awaited()
    with pytest.raises(ValueError):
        await call('get_task', dict(task=private_task['task']), actor)
