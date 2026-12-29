"""Agent delegation across installation restarts and delayed receipts."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_board import Client, KEY, complete_job, ok, prepare_team

pytestmark = pytest.mark.asyncio


async def test_missing_admission_retries_the_frozen_request_only_until_acknowledged():
    c = Client()
    key = await c.setup()
    c.page.plugin.get_config = lambda: {'delegated_plugin_tools': ['example/Notes:find_note']}
    call = c.host.workspace.call
    call.side_effect = TimeoutError
    await c.call('dispatch', id=key, agent='writer', note='Check this', error=True)
    first = call.await_args
    assert not c.host.tasks
    c = Client(c.host)
    call.side_effect = c.host.delegate
    board = await c.call('sync')
    assert call.await_args == first
    card = board['cards'][0]
    assert card['call_count'] == 1 and card['state'] == 'running'
    assert '_dispatch' not in str(board)
    ref = card['attempts'][0]['ref']
    assert ref == first.kwargs['request_id'] and list(c.host.tasks) == [ref]
    # Losing an acknowledged receipt (e.g. retention) must never recreate its Run.
    c.host.runs.clear()
    card = (await c.call('sync'))['cards'][0]
    assert card['state'] == 'failed' and card['attempts'][0]['reason'] == 'receipt_unavailable'
    assert call.await_args_list.count(first) == 2
    c.host.schedule.create.assert_not_awaited()


@pytest.mark.parametrize('status', ['failed', 'cancelled', 'timeout'])
async def test_terminal_receipts_complete_once_without_public_history(status):
    c = Client()
    key = await c.setup()
    runs = c.host.workspace.agent.runs = SimpleNamespace(list=AsyncMock(), events=AsyncMock())
    card = (await c.call('dispatch', id=key, agent='writer'))['cards'][0]
    attempt = card['attempts'][0]
    ref = attempt['ref']
    c.host.runs[ref]['status'] = 'claimed'
    assert (await c.call('sync'))['cards'][0]['attempts'][0]['status'] == 'queued'
    c.host.finish(status, '')
    board = await c.call('sync')
    assert board['cards'][0]['state'] == 'failed'
    trace = await c.page.plugin.handle('POST', '/trace', {'ref': ref})
    assert trace == {'id': attempt['agent_run'], 'status': status, 'items': [], 'active': False, 'has_more': False}
    assert board == await c.call('sync')
    runs.list.assert_not_awaited()
    runs.events.assert_not_awaited()
    c.host.schedule.get.assert_not_awaited()


async def test_board_applies_its_own_output_budget_to_longer_replies():
    c = Client()
    key = await c.setup()
    await c.call('dispatch', id=key, agent='writer')
    c.host.finish(output='a' * 5000)
    attempt = (await c.call('sync'))['cards'][0]['attempts'][0]
    assert attempt['output'] == 'a' * 4000 and attempt['truncated']


async def test_withheld_file_reply_does_not_block_or_complete_the_card():
    c = Client()
    key = await c.setup()
    card = (await c.call('dispatch', id=key, agent='writer', private_files=True))['cards'][0]
    ref = card['attempts'][0]['ref']
    assert c.host.tasks[ref]['action_spec']['private_files']
    c.host.finish(output='')
    c.host.runs[ref]['result_withheld'] = True
    failed = (await c.call('sync'))['cards'][0]
    assert failed['state'] == 'failed' and failed['attempts'][0]['reason'] == 'permission_denied'


async def test_explicit_files_survive_queue_but_never_share_a_directory_or_tool_context():
    c = Client()
    c.page.plugin.get_config = lambda: {'max_concurrent': 1, 'delegated_plugin_tools': ['example/Notes:find_note']}
    key = await c.setup()
    team = (await c.call('board'))['teams'][0]['id']
    board = await c.call('card', title='First', brief='Blocking task')
    await c.call('dispatch', id=board['cards'][0]['id'], agent='writer')
    for files in (['dup', 'dup'], 'input', [''], ['a'] * 21, [42]):
        await c.call('dispatch', id=key, agent='editor', artifact_ids=files, error=True)
    board = await c.call('dispatch', id=key, agent='editor', artifact_ids=['selected'], sandbox_scope='forged')
    assert board['cards'][1]['state'] == 'queued' and 'selected' not in str(board)
    c.host.finish()
    card = (await c.call('sync'))['cards'][1]
    assert card['team'] == team
    ref = card['attempts'][0]['ref']
    action = c.host.tasks[ref]['action_spec']
    assert action['artifact_ids'] == ['selected'] and 'private workspace' in action['prompt_template']
    assert not {'sandbox_scope', 'memory_scope', 'requested_tool_sources'} & action.keys()
    assert 'find_note' not in action['requested_tools']
    c.host.finish(output='Reviewed')
    c.host.runs[ref].update(output_artifact_ids=['published'], draft_ids=['private'])
    card = (await c.call('sync'))['cards'][1]
    assert card['attempts'][0]['output_artifact_ids'] == ['published']
    assert 'private' not in str(card) and 'selected' not in str(card)
    await c.call('status', id=key, state='in_progress')
    await c.call('dispatch', id=key, agent='writer', include_previous=True)
    next_action = c.host.workspace.call.call_args.kwargs['action_spec']
    assert 'artifact_ids' not in next_action and 'published' not in next_action['prompt_template']
    assert next_action['sandbox_scope'] == 'task:' + key
    c.host.finish()
    await c.call('sync')
    call = c.host.workspace.call
    call.side_effect = [{'ok': False, 'error': {'code': 'permission_denied'}}, ok({})]
    await c.call('remove', id=key, error=True)
    assert (await c.call('board'))['cards'][1]['id'] == key
    assert len((await c.call('remove', id=key))['cards']) == 1
    call.assert_awaited_with('artifact.release', artifact_id='published')


async def test_worker_feedback_requires_the_original_agent_and_both_host_run_fields():
    c = Client()
    key = await prepare_team(c)
    team = (await c.call('board'))['teams'][0]
    await c.call('team', **dict(team, overrides={'wake_comments': True}))
    flow = (await c.call('coordinate', id=key, confirmed=True))['cards'][0]['flow']
    complete_job(c, flow['planner'], {'steps': [{'member': 'm1', 'task': 'Draft'}]})
    flow = (await c.call('sync'))['cards'][0]['flow']
    attempt = flow['steps'][0]['attempts'][0]
    run = attempt['agent_run']
    info = dict(
        sender_id='scheduler',
        host_trigger='schedule',
        launcher_id='schedule_' + run,
        scheduled_agent_id='writer',
        schedule_task_uuid=run,
        schedule_run_uuid=run,
    )
    params = {'task': 'AT-001', 'request_id': 'one', 'text': 'Finished'}
    call = c.page.plugin.call_team_tool
    for key in ('scheduled_agent_id', 'schedule_task_uuid', 'schedule_run_uuid', 'launcher_id'):
        with pytest.raises(ValueError):
            await call('comment_task', params, SimpleNamespace(**{**info, key: 'another'}))
    for _ in range(2):
        await call('comment_task', params, SimpleNamespace(**info))
    card = json.loads(c.host.storage[KEY])['cards'][0]
    assert len(card['comments']) == 1 and card['pending_notes'] == [0]
    assert card['comments'][0]['worker_ref'] == attempt['ref']
