"""Exercise real Page projections, defaults, revision checks and execution limits."""

import json

import pytest

from test_board import Client, KEY, complete_job, flow_client, prepare_team

pytestmark = pytest.mark.asyncio


def configured(**config):
    client = Client()
    client.page.plugin.get_config = lambda: config
    return client, config


def stored(client):
    return json.loads(client.host.storage[KEY])


async def test_defaults_are_live_and_never_persisted_as_team_choices():
    c, config = configured(
        notify_chat=True,
        wake_comments=True,
        notice_language='zh',
        wide=False,
        color_mode='neutral',
    )
    key = await c.setup()
    initial = await c.call('board')
    assert initial['settings']['wide'] is False and initial['settings']['color_mode'] == 'neutral'
    team = initial['teams'][0]
    assert team['notify_chat'] and team['notice_language'] == 'zh'
    assert team['wake_comments']
    assert team['overrides'] == {}
    config.update(notify_chat=False, notice_language='ja')
    board = await c.call('comment', id=key, text='No options changed')
    team = board['teams'][0]
    assert not team['notify_chat'] and team['notice_language'] == 'ja'
    raw = stored(c)
    assert 'settings' not in raw and 'notice_language' not in raw['teams'][0]
    assert raw['teams'][0]['overrides'] == {}


async def test_per_team_off_and_batch_reset_require_idle_confirmation():
    c, config = configured(notify_chat=True, wake_comments=True)
    key = await prepare_team(c)
    team = (await c.call('board'))['teams'][0]
    assert team['wake_comments']
    params = {k: team[k] for k in ('id', 'name', 'leader', 'members')}
    for bad in ({'allow_tools': 'false'}, {'wide': False}, {'notice_language': 'xx'}):
        await c.call('team', **params, overrides=bad, error=True)
    saved = await c.call('team', **params, overrides={'notify_chat': False, 'wake_comments': False})
    assert not saved['teams'][0]['notify_chat']
    assert not saved['teams'][0]['wake_comments']
    await c.call('inherit', error=True)
    await c.call('inherit', confirmed=True, revision=c.revision - 1, error=True)
    await c.call('dispatch', id=key, agent='writer')
    await c.call('inherit', confirmed=True, error=True)
    c.host.finish()
    await c.call('sync')
    team = (await c.call('inherit', confirmed=True))['teams'][0]
    assert team['notify_chat'] and team['wake_comments'] and team['overrides'] == {}


async def test_page_hides_conversation_and_discards_obsolete_confirmation_data():
    c, config = configured(notify_chat=True, wake_comments=True)
    key = await prepare_team(c)
    raw = stored(c)
    raw['cards'][0].update(
        origin='private-scope',
        _route={'target_id': 'private-destination'},
        _chat_review={'code': 'private-code'},
        request_id='private-request',
        comments=[{'text': 'note', 'request_id': 'private-comment', 'worker_ref': 'private-ref'}],
    )
    c.host.storage[KEY] = json.dumps(raw).encode()
    board = await c.call('comment', id=key, text='Keep the old settings', silent=True)
    assert 'private-' not in json.dumps(board)
    assert board['cards'][0]['origin'] is True
    assert '_chat_review' not in stored(c)['cards'][0]


async def test_dispatch_limits_survive_reopening_and_handoff():
    c, _ = configured(max_concurrent=1, max_calls=2)
    key = await c.setup()
    team = (await c.call('board'))['teams'][0]
    second = (await c.call('card', team=team['id'], title='Other', brief='Another'))['cards'][0]['id']
    await c.call('dispatch', id=key, agent='writer')
    queued = await c.call('dispatch', id=second, agent='writer')
    assert queued['cards'][0]['state'] == 'queued' and queued['cards'][0]['call_count'] == 0
    await c.call('stop', id=second)
    c.host.finish(output='Original')
    await c.call('sync')
    await c.call('dispatch', id=key, agent='writer', error=True)
    await c.call('status', id=key, state='todo')
    board = await c.call('dispatch', id=key, agent='writer', note='Fix', include_previous=True)
    spec = c.host.schedule.create.call_args.kwargs['schedule_data']['action_spec']
    assert spec['agent_uuid'] == 'writer' and 'Original' in spec['prompt_template'] and 'Fix' in spec['prompt_template']
    assert board['cards'][-1]['call_count'] == 2
    c.host.finish(output='New')
    await c.call('sync')
    await c.call('status', id=key, state='in_progress')
    assert 'budget' in await c.call('dispatch', id=key, agent='writer', error=True)
    assert 'budget' in await c.call('coordinate', id=key, confirmed=True, error=True)
    assert len(c.host.tasks) == 2


async def test_parallel_planning_does_not_exceed_remaining_budget():
    c, _ = configured(max_calls=2)
    key = await prepare_team(c)
    flow = (await c.call('coordinate', id=key, confirmed=True))['cards'][0]['flow']
    complete_job(c, flow['planner'], {'steps': [{'member': 'm1', 'task': 'One'}, {'member': 'm2', 'task': 'Two'}]})
    card = (await c.call('sync'))['cards'][0]
    assert card['call_count'] == 2
    complete_job(c, card['flow']['steps'][0], 'Done')
    card = (await c.call('sync'))['cards'][0]
    assert card['state'] == 'failed' and card['flow']['reason'] == 'budget_exhausted'
    assert len(c.host.tasks) == 2


@pytest.mark.parametrize('decision', ['ready', 'revise'])
async def test_no_automatic_revisions_but_reopened_card_can_be_assigned(decision):
    c, _ = configured(max_revisions=0)
    key = await prepare_team(c)
    flow = (await c.call('coordinate', id=key, confirmed=True))['cards'][0]['flow']
    complete_job(c, flow['planner'], {'steps': [{'member': 'm1', 'task': 'One'}]})
    step = (await c.call('sync'))['cards'][0]['flow']['steps'][0]
    complete_job(c, step, 'Done')
    review = (await c.call('sync'))['cards'][0]['flow']['reviews'][0]
    complete_job(c, review, {'decision': decision, 'step': 1, 'summary': 'Initial review'})
    card = (await c.call('sync'))['cards'][0]
    assert len(c.host.tasks) == 3
    if decision == 'revise':
        assert card['state'] == 'failed' and card['flow']['reason'] == 'revision_limit'
    else:
        assert card['state'] == 'done'
        await c.call('status', id=key, state='todo')
        board = await c.call('dispatch', id=key, agent='lead', note='Refine', include_previous=True)
        assert board['cards'][0]['call_count'] == 4
        spec = c.host.schedule.create.call_args.kwargs['schedule_data']['action_spec']
        assert spec['agent_uuid'] == 'lead' and 'Refine' in spec['prompt_template']


async def test_workflow_rerun_pins_original_definition_and_retains_result():
    c, rows, key = await flow_client()
    await c.call('coordinate', id=key, confirmed=True)
    c.host.finish(output=json.dumps({'workflow_uuid': 'wf', 'execution_uuid': 'e2', 'output': 'First', 'steps': []}))
    await c.call('sync')
    await c.call('status', id=key, state='in_progress')
    rows[0]['updated_at'] = 'v2'
    await c.call('coordinate', id=key, confirmed=True, error=True)
    rows[0]['updated_at'] = 'v1'
    b = await c.call('coordinate', id=key, confirmed=True)
    assert b['cards'][0]['attempts'][0]['output'] == 'First'
    spec = c.host.schedule.create.call_args.kwargs['schedule_data']['action_spec']
    assert spec['workflow_uuid'] == 'wf' and 'First' not in spec['input_text']
