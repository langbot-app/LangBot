"""Exercise the plugin's actual tool and event handlers with fake Host services."""

import json
import runpy
import sys
from unittest.mock import patch

import pytest
import yaml
from langbot_plugin.api.entities import events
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


async def test_plugin_only_registers_task_and_context_handlers():
    client, call, task = await delivered()
    schemas = sorted((PLUGIN / 'components/tools').glob('*.yaml'))
    assert len(schemas) == 8
    actions = []
    for schema in schemas:
        definition = yaml.safe_load(schema.read_text())
        tool = handlers[definition['execution']['python']['attr']]()
        actions.append(tool.action)
        assert definition['metadata']['name'] == f'agent_team_{tool.action}'
        tool.plugin = client.page.plugin
        if tool.action == 'get_task':
            response = json.loads(await tool.call({'task': task}, human(), 1))
            assert response['ok'] and response['state'] == 'done' and response['output'] == 'First draft'
    assert set(actions) == {
        'get_task',
        'list_tasks',
        'list_teams',
        'create_task',
        'create_subtask',
        'comment_task',
        'supplement_task',
        'dispatch_task',
    }
    listener = TeamContext()
    assert events.GroupNormalMessageReceived not in listener.registered_handlers
    assert events.PersonNormalMessageReceived not in listener.registered_handlers
    for action in ('accept_task', 'revise_task', 'status'):
        with pytest.raises(ValueError):
            await call(action, {'task': task, 'state': 'done'}, human())
    assert not (await call('list_tasks', {'needs_me': True}, human()))['tasks']


async def test_private_sdk_message_receipt_cannot_be_read_by_a_debug_turn():
    client, call, team = await tool_client()
    bot = human(room='alice')
    bot.launcher_type.value = 'person'
    task = (await call('create_task', new_card(team), bot))['task']
    await call('dispatch_task', dict(task=task, target='writer'), bot)
    client.host.finish()
    await client.call('sync')
    assert (await call('get_task', dict(task=task), bot))['output'] == 'Draft'
    bot.host_trigger = None
    with pytest.raises(ValueError):
        await call('get_task', dict(task=task), bot)


async def test_debug_without_a_bot_keeps_tool_access_but_cannot_send_chat_notices():
    client, call, team = await tool_client()
    debug = caller(bot=None)
    assert (await call('list_teams', {}, debug))['teams']
    card = await call('create_task', new_card(team), debug)
    await call('dispatch_task', {'task': card['task'], 'target': 'writer'}, debug)
    client.host.finish()
    await client.call('sync')
    assert 'notification' not in await call('get_task', {'task': card['task']}, debug)
    with pytest.raises(ValueError):
        await call('list_teams', {}, human(bot=None))
