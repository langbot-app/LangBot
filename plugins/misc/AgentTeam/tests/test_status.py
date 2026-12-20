"""Task state is a Page decision, independent of execution receipts and chat authority."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_board import Client, KEY, caller, complete_job, new_card, notification_team, ok, prepare_team, tool_client

pytestmark = pytest.mark.asyncio


def stored(client):
    return json.loads(client.host.storage[KEY])


def persist(client, board):
    client.host.storage[KEY] = json.dumps(board).encode()


async def finish_plan(client, summary='Summary'):
    planner = (await client.call('board'))['cards'][0]['flow']['planner']
    complete_job(client, planner, {'steps': [{'member': 'm1', 'task': 'Draft'}]})
    worker = (await client.call('sync'))['cards'][0]['flow']['steps'][0]
    complete_job(client, worker, 'Draft')
    review = (await client.call('sync'))['cards'][0]['flow']['reviews'][0]
    complete_job(client, review, {'decision': 'ready', 'summary': summary})
    return (await client.call('sync'))['cards'][0]


async def test_manual_state_is_revision_bound_never_executes_or_creates_a_receipt():
    c = Client()
    board = await c.call('card', title='Organize files', brief='Decide later')
    key = board['cards'][0]['id']
    for invalid in ('review', 'failed', 'queued', 'running', 'submitting', None, [], False):
        await c.call('status', id=key, state=invalid, error=True)
    assert board == await c.call('board')
    active = await c.call('status', id=key, state='in_progress')
    await c.call('status', id=key, state='done', revision=board['revision'], error=True)
    assert active == await c.call('board')
    await c.call('properties', id=key, owner='writer')
    for state in ('done', 'todo', 'in_progress', 'done'):
        card = (await c.call('status', id=key, state=state, owner='editor', agent='editor', confirmed=True))['cards'][0]
        assert card['state'] == state and card['status_changed_at']
        assert ('completed_at' in card) == (state == 'done')
        assert card['owner'] == 'writer' and not card['attempts'] and not card['call_count']
    assert not c.host.tasks
    await c.call('accept', id=key, error=True)
    await c.call('rework', id=key, note='Unneeded', confirmed=True, error=True)
    await c.call('dispatch', id=key, agent='writer', error=True)
    await c.call('status', id=key, state='in_progress')
    await c.call('dispatch', id=key, agent='writer')
    assert len(c.host.tasks) == 1


async def test_system_owned_states_reject_manual_changes():
    c = Client()
    c.page.plugin.get_config = lambda: {'max_concurrent': 1}
    key = await prepare_team(c)
    await c.call('coordinate', id=key, confirmed=True)
    await c.call('status', id=key, state='done', error=True)
    queued = (await c.call('card', title='Later', brief='Second'))['cards'][0]['id']
    board = await c.call('dispatch', id=queued, agent='writer')
    assert board['cards'][0]['state'] == 'queued'
    await c.call('status', id=queued, state='todo', error=True)
    assert board == await c.call('board')
    await c.call('stop', id=queued)
    assert len(c.host.tasks) == 1

    other = Client()
    key = await other.setup()
    other.host.schedule.create.side_effect = TimeoutError
    await other.call('dispatch', id=key, agent='writer', error=True)
    board = await other.call('board')
    assert board['cards'][0]['state'] == 'submitting'
    await other.call('status', id=key, state='done', error=True)
    assert board == await other.call('board')


async def test_failed_receipt_survives_manual_done_without_disclosing_failed_output():
    c, bot, plugin, target = await notification_team()
    c.host.finish(status='failed', output='Diagnostic')
    card = (await c.call('sync'))['cards'][0]
    assert card['state'] == 'failed'
    for state in ['in_progress', 'todo', 'done']:
        changed = (await c.call('status', id=card['id'], state=state))['cards'][0]
        assert changed['state'] == state and changed['attempts'] == card['attempts']
        assert changed['call_count'] == 1
        assert 'output' not in await plugin.call_team_tool('get_task', target, bot)
        await c.call('sync')
    plugin.send_message.assert_awaited_once()
    assert len(c.host.tasks) == 1


async def test_old_review_state_and_pending_leader_feedback_recover_without_replaying_delivery():
    c = Client()
    key = await prepare_team(c)
    t = (await c.call('board'))['teams'][0]
    await c.call('team', **dict(t, overrides={'wake_comments': True}))
    await c.call('coordinate', id=key, confirmed=True)
    initial = await finish_plan(c)
    assert initial['state'] == 'done' and initial['flow']['steps'][0]['state'] == 'review'
    await c.call('comment', id=key, text='Double-check')
    old = stored(c)
    old['cards'][0].update(state='review', _chat_review={'code': 'unused'})
    persist(c, old)
    c = Client(c.host)
    migrated = (await c.call('board'))['cards'][0]
    assert migrated['state'] == 'done' and migrated['pending_notes'] == [0]
    assert migrated['flow'] == initial['flow']
    await c.call('status', id=key, state='in_progress', error=True)
    await c.call('remove', id=key, error=True)
    await c.call('dispatch', id=key, agent='writer', error=True)
    active = (await c.call('sync'))['cards'][0]
    assert active['state'] == 'running' and active['attempts'][0]['followup'] == [0]
    assert '_chat_review' not in stored(c)['cards'][0]
    c.host.finish(output='Updated summary')
    updated = (await c.call('sync'))['cards'][0]
    assert updated['state'] == 'done' and updated['call_count'] == 4
    old = stored(c)
    old['cards'][0]['state'] = 'review'
    persist(c, old)
    restored = (await Client(c.host).call('sync'))['cards'][0]
    assert restored == updated and restored['attempts'][0]['output'] == 'Updated summary'
    assert len(c.host.tasks) == 4


async def test_repeated_plans_keep_history_trace_and_original_budget_across_restart():
    c = Client()
    key = await prepare_team(c)
    await c.call('dispatch', id=key, agent='editor')
    schedule = c.host.finish(output='A private page result')
    c.host.runs[schedule][0]['agent_run_id'] = 'old-id'
    first = (await c.call('sync'))['cards'][0]
    await c.call('status', id=key, state='in_progress')
    await c.call('coordinate', id=key, confirmed=True)
    second = await finish_plan(c, 'second')
    await c.call('status', id=key, state='todo')
    c = Client(c.host)
    await c.call('board')
    await c.call('coordinate', id=key, confirmed=True)
    third = await finish_plan(c, 'third')
    assert third['call_count'] == len(c.host.tasks) == 7
    assert third['history'] == [{'flow': None, 'attempts': first['attempts']}, {'flow': second['flow'], 'attempts': []}]
    assert third['flow']['summary'] == 'third'
    old = first['attempts'][0]
    runs = c.host.workspace.agent.runs = SimpleNamespace(
        events=AsyncMock(
            return_value=ok(
                {
                    'items': [],
                    'run': {
                        'agent_id': 'editor',
                        'run_id': 'old-id',
                        'event_id': 'schedule:' + old['run'],
                        'status': 'completed',
                        'finished_at_ms': 1,
                    },
                }
            )
        )
    )
    result = await c.page.plugin.handle('POST', '/trace', {'ref': old['ref']})
    assert result['id'] == 'old-id' and result['status'] == 'completed'
    runs.events.assert_awaited_once_with(processor_id='editor', run_id='old-id', after_sequence=None)
    await c.call('status', id=key, state='todo')
    c.page.plugin.get_config = lambda: {'max_calls': 7}
    await c.call('coordinate', id=key, confirmed=True, error=True)
    await c.call('dispatch', id=key, agent='writer', error=True)
    assert len(c.host.tasks) == 7


async def test_tool_dispatch_idempotency_survives_page_status_edit_and_team_rerun():
    c, bot, plugin, target = await notification_team()
    c.host.finish(output='Shared')
    card = (await c.call('sync'))['cards'][0]
    key = card['id']
    assert card['state'] == 'done'
    assert '任务已完成' in str(plugin.send_message.call_args.kwargs['message_chain'])
    assert (await plugin.call_team_tool('get_task', target, bot))['output'] == 'Shared'
    await c.call('status', id=key, state='todo')
    await plugin.call_team_tool('dispatch_task', target, bot)
    assert len(c.host.tasks) == 1
    await c.call('coordinate', id=key, confirmed=True)
    await finish_plan(c, 'Page only')
    detail = await plugin.call_team_tool('get_task', target, bot)
    assert 'steps' not in detail and 'output' not in detail
    assert 'Page only' not in str(detail)
    assert len(c.host.tasks) == 4
    plugin.send_message.assert_awaited_once()


async def test_tool_cannot_publish_work_first_started_on_the_page():
    c, call, team = await tool_client()
    who = caller()
    task = (await call('create_task', new_card(team), who))['task']
    key = (await c.call('board'))['cards'][0]['id']
    await c.call('coordinate', id=key, confirmed=True)
    await finish_plan(c, 'Page only')
    await c.call('status', id=key, state='todo')
    with pytest.raises(ValueError):
        await call('dispatch_task', dict(task=task, target='team'), who)
    with pytest.raises(ValueError):
        await call('supplement_task', dict(task=task, text='Extra', request_id='amend'), who)
    assert 'output' not in await call('get_task', dict(task=task), who)
    assert len(c.host.tasks) == 3


async def test_pending_feedback_defers_one_final_notification_and_hides_followup():
    c, call, team = await tool_client()
    await c.call('team', **dict(team, overrides={'notify_chat': True, 'wake_comments': True}))
    bot = caller()
    bot.host_trigger = 'bot_message'
    c.page.plugin.send_message = AsyncMock()
    task = (await call('create_task', new_card(team), bot))['task']
    await call('dispatch_task', dict(task=task, target='team'), bot)
    card = (await c.call('board'))['cards'][0]
    await c.call('comment', id=card['id'], text='Private feedback')
    first = await finish_plan(c)
    assert first['state'] == 'running' and first['attempts'][0]['followup'] == [0]
    c.page.plugin.send_message.assert_not_awaited()
    c.host.finish(output='Private followup')
    updated = (await c.call('sync'))['cards'][0]
    assert updated['state'] == 'done'
    await c.call('sync')
    c.page.plugin.send_message.assert_awaited_once()
    message = str(c.page.plugin.send_message.call_args.kwargs['message_chain'])
    assert 'Task completed' in message and 'Private' not in message
    assert 'output' not in await call('get_task', dict(task=task), bot)
