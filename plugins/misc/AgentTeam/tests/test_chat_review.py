"""Exercise the plugin's actual tool and event handlers with fake Host services."""

import asyncio
import json
import runpy
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import yaml
from langbot_plugin.api.entities import events
from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain, Quote
from test_board import Client, PLUGIN, caller, new_card, tool_client

with patch.object(sys, 'path', [str(PLUGIN), *sys.path]):
    import team_tools as tools

    TeamContext = runpy.run_path(str(PLUGIN / 'components/event_listener/context.py'))['TeamContext']
    handlers = runpy.run_path(str(PLUGIN / 'components/tools/team.py'))

pytestmark = pytest.mark.asyncio


def human(sender='alice', **kwargs):
    session = caller(sender, **kwargs)
    session.host_trigger = 'bot_message'
    return session


async def answer(plugin, phrase, *, sender='alice', room='chat', bot='bot', quoted=False):
    listener = TeamContext()
    listener.plugin = plugin
    parts = [Plain(text=phrase)]
    if quoted:
        parts.append(Quote(id='quote', origin=MessageChain([])))
    event = SimpleNamespace(
        text_message=phrase,
        message_chain=MessageChain(parts),
        launcher_type='group',
        launcher_id=room,
        sender_id=sender,
        reply_message_chain=None,
    )
    ctx = SimpleNamespace(event=event, get_bot_uuid=AsyncMock(return_value=bot), prevent_default=Mock())
    await listener.registered_handlers[events.GroupNormalMessageReceived][0](ctx)
    return str(event.reply_message_chain) if ctx.prevent_default.called else None


async def delivered():
    client, call, team = await tool_client()
    bot = human()
    created = await call('create_task', new_card(team), bot)
    task = created['task']
    await call('dispatch_task', {'task': task, 'target': 'writer'}, bot)
    client.host.finish(output='First draft')
    await client.call('sync')
    return client, call, task


async def test_team_discovery_no_implicit_text_matching():
    first = dict(id='en', name='Writing')
    second = dict(id='zh', name='设计')
    teams = {'en': first, 'zh': second}
    assert tools.choose_team(teams, 'zh') == second
    assert tools.choose_team(teams, 'writing') == first
    for requested in ('', '设计说明', 'write'):
        with pytest.raises(ValueError):
            tools.choose_team(teams, requested)
    assert tools.choose_team({'zh': second}, '') == second


async def test_supplement_does_not_execute_until_dispatch():
    client = Client()
    await client.call(
        'team',
        name='Team',
        leader='writer',
        members=[{'id': 'writer', 'role': 'Author'}, {'id': 'editor', 'role': 'Editor'}],
    )
    call = client.page.plugin.call_team_tool
    bot = human()
    params = dict(title='Memo', brief='Draft', request_id='create')
    card = await call('create_task', params, bot)
    task = card['task']
    note = dict(task=task, text='Add a date', request_id='supplement')
    for _ in range(2):
        await call('supplement_task', note, bot)
    assert await call('create_task', params, bot) == card
    assert (await call('get_task', {'task': task}, bot))['brief'].count(note['text']) == 1
    with pytest.raises(ValueError):
        await call('supplement_task', dict(note, text='Different note'), bot)
    assert not client.host.tasks
    for _ in range(2):
        await call('dispatch_task', dict(task=task, target='team'), bot)
    assert len(client.host.tasks) == 1
    action = next(iter(client.host.tasks.values()))['action_spec']
    assert action['agent_uuid'] == 'writer' and note['text'] in action['prompt_template']
    with pytest.raises(ValueError):
        await call('supplement_task', dict(note, request_id='too-late'), bot)


async def test_only_original_human_can_accept_even_if_model_claims_confirmation():
    c, call, task = await delivered()
    params = dict(task=task, request_id='review', confirmed=True)
    proposal = await call('accept_task', params, human())
    assert await call('accept_task', params, human()) == proposal
    assert proposal['state'] == 'review' and proposal['confirmation_required']
    assert (await call('list_tasks', {'needs_me': True}, human()))['tasks'][0]['task'] == task
    assert (await call('list_tasks', {'needs_me': True}, human('bob')))['tasks'] == []
    code = proposal['reply_options'][1]
    restarted = Client(c.host)
    plugin = restarted.page.plugin
    for wrong in [dict(sender='bob'), dict(room='elsewhere'), dict(bot='other'), dict(sender='scheduler')]:
        assert '已验收' not in await answer(plugin, code, **wrong)
    assert not await answer(plugin, code, quoted=True)
    assert not await answer(plugin, 'forward: ' + code)
    assert '已验收' not in await answer(plugin, code.replace('验收', '返工'))
    assert (await plugin.load())['cards'][0]['state'] == 'review'
    replies = await asyncio.gather(answer(plugin, code), answer(plugin, code))
    assert sum('已验收' in r for r in replies) == 1
    assert (await plugin.load())['cards'][0]['state'] == 'done'
    assert not (await call('list_tasks', {'needs_me': True}, human()))['tasks']


async def test_revision_requires_user_and_only_chat_attempts_stay_visible():
    c, call, task = await delivered()
    params = dict(task=task, request_id='review', text='Use dates')
    plugin = c.page.plugin
    for sender in (caller(), human('bob'), human(bot='other'), human('scheduler')):
        with pytest.raises(ValueError):
            await call('revise_task', params, sender)
    for index in range(2):
        proposal = await call('revise_task', dict(params, request_id=str(index)), human())
        assert len(c.host.tasks) == index + 1
        phrase = proposal['reply_options'][0]
        assert 'Revision requested' in await answer(plugin, phrase)
        assert 'Revision requested' not in await answer(plugin, phrase)
        assert len(c.host.tasks) == index + 2
        c.host.finish(output=f'Revision {index}')
        await c.call('sync')
        assert (await call('get_task', {'task': task}, human()))['output'] == f'Revision {index}'
    before = await call('accept_task', dict(task=task, request_id='approval'), human())
    board = await c.call('board')
    await c.call('dispatch', id=board['cards'][0]['id'], agent='editor')
    c.host.finish(output='Board only')
    await c.call('sync')
    assert 'output' not in await call('get_task', {'task': task}, human())
    assert 'Accepted' not in await answer(plugin, before['reply_options'][0])
    with pytest.raises(ValueError):
        await call('revise_task', params, human())


async def test_revalidate_linked_subtasks_expiry_and_revocation_before_consuming():
    c, call, task = await delivered()
    params = dict(task=task, request_id='review')
    proposal = await call('accept_task', params, human())
    phrase = proposal['reply_options'][0]
    plugin = c.page.plugin
    with patch('team_tools.time.time', return_value=proposal['expires_at']):
        assert 'Accepted' not in await answer(plugin, phrase)
    await call('create_subtask', dict(parent=task, title='Check', brief='Read', request_id='child'), human())
    assert 'Accepted' not in await answer(plugin, phrase)
    with pytest.raises(ValueError, match='linked'):
        await call('accept_task', params, human())
    board = await c.call('board')
    await c.call('remove', id=board['cards'][0]['id'])
    board = await c.call('board')
    await c.call('team', **dict(board['teams'][0], description='Revised'))
    assert 'Accepted' not in await answer(plugin, phrase)


async def test_tool_schemas_dispatch_registered_actions_without_real_delivery():
    c, _, task = await delivered()
    for action in ('accept', 'revise', 'supplement'):
        path = PLUGIN / f'components/tools/agent_team_{action}_task.yaml'
        definition = yaml.safe_load(path.read_text())
        tool = handlers[definition['execution']['python']['attr']]()
        tool.plugin = c.page.plugin
        assert tool.action == action + '_task'
        args = {'task': task, 'request_id': action, 'text': 'Amend'}
        result = json.loads(await tool.call(args, human(), 1))
        assert result['ok'] == (action != 'supplement')
        assert '_route' not in result and '_chat_review' not in result


async def test_private_sdk_message_receipt_cannot_be_read_by_a_debug_turn():
    from langbot_plugin.api.entities.builtin.platform.entities import Friend
    from langbot_plugin.api.entities.builtin.platform.events import FriendMessage
    from langbot_plugin.api.entities.context import EventContext

    client, call, team = await tool_client()
    bot = human(room='alice')
    bot.launcher_type.value = 'person'
    task = (await call('create_task', new_card(team), bot))['task']
    await call('dispatch_task', dict(task=task, target='writer'), bot)
    client.host.finish()
    await client.call('sync')
    pending = await call('accept_task', dict(task=task, request_id='approve'), bot)
    phrase = pending['reply_options'][2]
    bot.host_trigger = None
    with pytest.raises(ValueError):
        await call('get_task', dict(task=task), bot)
    assert '_chat_review' not in (await client.call('board'))['cards'][0]
    chain = MessageChain([Plain(text=phrase)])
    event = events.PersonNormalMessageReceived(
        launcher_type='person',
        launcher_id='alice',
        sender_id='alice',
        text_message=phrase,
        message_event=FriendMessage(sender=Friend(id='alice', nickname=None, remark=None), message_chain=chain),
        message_chain=chain,
    )
    ctx = EventContext.from_event(event)
    listener = TeamContext()
    listener.plugin = client.page.plugin
    with patch.object(EventContext, 'get_bot_uuid', AsyncMock(return_value='bot')):
        await listener.registered_handlers[events.PersonNormalMessageReceived][0](ctx)
    assert ctx.is_prevented_default() and '承認しました' in str(ctx.event.reply_message_chain)
    assert (await client.call('board'))['cards'][0]['state'] == 'done'


async def test_debug_without_a_bot_keeps_tool_access_but_cannot_open_chat_confirmations():
    client, call, team = await tool_client()
    debug = caller(bot=None)
    assert (await call('list_teams', {}, debug))['teams']
    card = await call('create_task', new_card(team), debug)
    await call('dispatch_task', {'task': card['task'], 'target': 'writer'}, debug)
    client.host.finish()
    await client.call('sync')
    with pytest.raises(ValueError):
        await call('accept_task', {'task': card['task'], 'request_id': 'x'}, debug)
    with pytest.raises(ValueError):
        await call('list_teams', {}, human(bot=None))
