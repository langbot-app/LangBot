"""Task targets, bounded collaborative routing and native schedule isolation."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from test_board import KEY, AgentTeam, Client, complete_job, flow_client, new_card, prepare_team, tool_client

pytestmark = pytest.mark.asyncio


async def test_inbox_project_and_target_do_not_require_any_teams():
    c = Client()
    await c.call('project', name='Inbox')
    b = await c.call('card', title='Draft', brief='Brief', project='Inbox')
    assert not b['teams'] and b['projects'] == ['Inbox']
    card = b['cards'][0]
    assert not card['team'] and not card.get('owner') and not card.get('workflow')
    await c.call('coordinate', id=card['id'], confirmed=True, error=True)
    await c.call('properties', id=card['id'], owner='writer', project='Release')
    b = await c.call('dispatch', id=card['id'], agent='writer')
    assert b['cards'][0]['state'] == 'running'
    assert b['projects'] == ['Inbox', 'Release']
    c.host.finish()
    await c.call('sync')
    await c.call('status', id=card['id'], state='in_progress')
    await c.call('dispatch', id=card['id'], agent='writer', note='Refine')
    c.host.finish()
    assert (await c.call('sync'))['cards'][0]['state'] == 'done'
    assert len(c.host.tasks) == 2


async def test_workflow_is_a_pinned_peer_not_a_team():
    c, rows, key = await flow_client()
    assert (await c.call('board'))['teams'] == []
    await c.call('dispatch', id=key, agent='writer', error=True)
    await c.call('card', title='X', brief='b', owner='writer', workflow_id='wf', workflow_version='v1', error=True)
    await c.call('properties', id=key, workflow_id='', owner='writer')
    await c.call('properties', id=key, workflow_id='wf', workflow_version='v1', owner='')
    rows[0].update(updated_at='v2')
    await c.call('coordinate', id=key, confirmed=True, error=True)
    assert not c.host.tasks


def freeze_clock(monkeypatch, year):
    # The test client loads the plugin with runpy rather than importing main.
    monkeypatch.setitem(AgentTeam.sync.__globals__, 'now', lambda: datetime(year, 1, 1, tzinfo=timezone.utc))


async def test_queue_survives_restart_and_drains_once_in_arrival_order(monkeypatch):
    freeze_clock(monkeypatch, 2026)
    c = Client()
    c.page.plugin.get_config = lambda: dict(max_concurrent=1)
    first = await prepare_team(c)
    t = (await c.call('board'))['teams'][0]
    second = (await c.call('card', team=t['id'], title='Two', brief='Second'))['cards'][0]['id']
    third = (await c.call('card', title='Three', brief='Third'))['cards'][0]['id']
    await c.call('dispatch', id=first, agent='writer')
    await c.call('dispatch', id=second, agent='editor')
    b = await c.call('coordinate', id=third, confirmed=True, error=True)
    await c.call('properties', id=third, team=t['id'])
    b = await c.call('coordinate', id=third, confirmed=True)
    assert [x['state'] for x in b['cards']] == ['queued', 'queued', 'running']
    assert '_queued' not in str(b) and '_queue_revision' not in str(b)
    await c.call('dispatch', id=second, agent='editor', error=True)
    assert len(c.host.tasks) == 1
    c = Client(c.host)
    c.page.plugin.get_config = lambda: dict(max_concurrent=1)
    c.host.finish()
    b = await c.call('sync')
    assert [x['state'] for x in b['cards']] == ['queued', 'running', 'done']
    assert len(c.host.tasks) == 2
    c.host.finish()
    b = await c.call('sync')
    assert b['cards'][0]['flow']['phase'] == 'planning'
    await c.call('sync')
    assert [task['action_spec']['agent_uuid'] for task in c.host.tasks.values()] == ['writer', 'editor', 'lead']


async def test_stopped_workflow_rejoins_behind_waiting_agent(monkeypatch):
    freeze_clock(monkeypatch, 2026)
    c, _, workflow = await flow_client()
    c.page.plugin.get_config = lambda: dict(max_concurrent=1)
    first = await prepare_team(c)
    other = (await c.call('card', title='Other', brief='Next'))['cards'][0]['id']
    await c.call('dispatch', id=first, agent='writer')
    await c.call('coordinate', id=workflow, confirmed=True)
    await c.call('dispatch', id=other, agent='editor')
    await c.call('stop', id=workflow)
    freeze_clock(monkeypatch, 2025)
    await c.call('coordinate', id=workflow, confirmed=True)
    c.host.finish()
    await c.call('sync')
    assert [task['action_spec'].get('agent_uuid') for task in c.host.tasks.values()] == ['writer', 'editor']
    c.host.finish()
    await c.call('sync')
    tasks = list(c.host.tasks.values())
    assert len(tasks) == 3 and tasks[-1]['action_spec']['workflow_uuid'] == 'wf'


async def test_legacy_queue_drains_by_timestamp_before_new_entries(monkeypatch):
    freeze_clock(monkeypatch, 2026)
    c = Client()
    c.page.plugin.get_config = lambda: dict(max_concurrent=1)
    first = await prepare_team(c)
    await c.call('dispatch', id=first, agent='writer')
    for agent in ('editor', 'lead'):
        key = (await c.call('card', title=agent, brief='Waiting'))['cards'][0]['id']
        await c.call('dispatch', id=key, agent=agent)
    board = json.loads(c.host.storage[KEY])
    for card, second in zip(board['cards'][:2], (2, 1)):
        card.pop('_queue_revision', None)
        card['_queued']['since'] = f'2099-01-01T00:00:0{second}+00:00'
    c.host.storage[KEY] = json.dumps(board).encode()
    key = (await c.call('card', title='New', brief='Last'))['cards'][0]['id']
    await c.call('dispatch', id=key, agent='writer')
    for _ in range(3):
        c.host.finish()
        await c.call('sync')
    agents = [task['action_spec']['agent_uuid'] for task in c.host.tasks.values()]
    assert agents == ['writer', 'editor', 'lead', 'writer']


async def start(mode='direct'):
    c = Client()
    key = await prepare_team(c)
    t = (await c.call('board'))['teams'][0]
    await c.call('team', **dict(t, collaboration=mode, description='Analysis'))
    b = await c.call('coordinate', id=key, confirmed=True)
    complete_job(c, b['cards'][0]['flow']['planner'], {'steps': [{'member': 'm1', 'task': 'Start'}]})
    b = await c.call('sync')
    return c, b['cards'][0]['flow']


async def test_member_handoff_runs_next_member_without_intermediate_leader():
    c, flow = await start()
    complete_job(c, flow['steps'][0], {'output': 'Draft', 'handoff': {'member': 'm2', 'task': 'Check'}})
    flow = (await c.call('sync'))['cards'][0]['flow']
    assert not flow['reviews']
    step = flow['steps'][1]
    assert step['member']['id'] == 'editor' and step['depends'] == [1]
    assert 'Draft' in c.host.tasks[step['attempts'][0]['ref']]['action_spec']['prompt_template']
    complete_job(c, step, 'Approved')
    flow = (await c.call('sync'))['cards'][0]['flow']
    complete_job(c, flow['reviews'][0], {'decision': 'ready', 'summary': 'Ready'})
    assert (await c.call('sync'))['cards'][0]['state'] == 'done'
    assert len(c.host.tasks) == 4


@pytest.mark.parametrize(
    'handoff',
    [
        {'member': 'm1', 'task': 'Loop'},
        {'member': 'outside', 'task': 'Wrong'},
        {'member': 'm2', 'task': 'Review', 'workflow': 'bad'},
    ],
)
async def test_unauthorized_handoff_goes_back_to_leader(handoff):
    c, flow = await start()
    complete_job(c, flow['steps'][0], {'output': 'X', 'handoff': handoff})
    flow = (await c.call('sync'))['cards'][0]['flow']
    assert len(flow['steps']) == 1
    leader = flow['reviews'][0]
    assert leader['member']['id'] == 'lead' and leader['escalation']
    assert len(c.host.tasks) == 3


async def test_member_ping_pong_stops_and_escalates():
    c, flow = await start()
    for target in ['m2', 'm1', 'm2', 'm1']:
        complete_job(c, flow['steps'][-1], {'output': 'D', 'handoff': {'member': target, 'task': 'Check'}})
        flow = (await c.call('sync'))['cards'][0]['flow']
    assert flow['reviews'][-1]['escalation'] == 'handoff_limit'
    assert len(flow['steps']) == 4


async def test_failure_goes_back_to_leader_for_repair():
    c, flow = await start()
    complete_job(c, flow['steps'][0], '', 'failed')
    flow = (await c.call('sync'))['cards'][0]['flow']
    assert flow['reviews'][0]['escalation'] == 'member_failed'
    complete_job(c, flow['reviews'][0], {'decision': 'revise', 'step': 1, 'summary': 'Try once more'})
    b = await c.call('sync')
    assert len(b['cards'][0]['flow']['steps'][0]['attempts']) == 2


async def test_leader_can_choose_next_assignment_and_rerunning_preserves_rules():
    c, flow = await start('leader')
    complete_job(c, flow['steps'][0], 'First')
    flow = (await c.call('sync'))['cards'][0]['flow']
    complete_job(c, flow['reviews'][0], {'decision': 'assign', 'member': 'm2', 'task': 'Read result'})
    flow = (await c.call('sync'))['cards'][0]['flow']
    complete_job(c, flow['steps'][1], 'Second')
    flow = (await c.call('sync'))['cards'][0]['flow']
    complete_job(c, flow['reviews'][-1], {'decision': 'ready', 'summary': 'Done'})
    b = await c.call('sync')
    assert b['cards'][0]['flow']['revision_count'] == 0
    key = b['cards'][0]['id']
    previous = b['cards'][0]['flow']
    await c.call('status', id=key, state='todo')
    restarted = await c.call('coordinate', id=key, confirmed=True)
    card = restarted['cards'][0]
    assert card['history'] == [{'flow': previous, 'attempts': []}]
    assert card['call_count'] == b['cards'][0]['call_count'] + 1
    spec = c.host.workspace.call.call_args.kwargs['action_spec']
    assert json.loads(spec['prompt_template'].splitlines()[-1])['team_instructions'] == 'Cite sources.'


def native(agent='lead', occurrence='slot-1', run='run', trigger='member_schedule'):
    return SimpleNamespace(
        host_trigger=trigger,
        scheduled_agent_id=agent,
        schedule_task_uuid='native',
        schedule_occurrence_key=occurrence,
        schedule_run_uuid=run,
        sender_id='scheduler',
        launcher_id='schedule_native',
    )


async def test_trusted_scheduled_entry_stays_scoped_and_retries_once():
    c, call, team = await tool_client()
    assert not (await call('list_teams', {}, native('elsewhere')))['teams']
    assert len((await call('list_teams', {}, native()))['teams']) == 1
    with pytest.raises(ValueError):
        await call('create_task', new_card(team), native('elsewhere'))
    params = new_card(team)
    first = await call('create_task', params, native())
    for session in (native(), native(run='retry')):
        assert (await call('create_task', params, session))['task'] == first['task']
        await call('dispatch_task', dict(task=first['task'], target='team'), session)
    assert len(c.host.tasks) == 1
    assert not (await call('list_tasks', {}, native(occurrence='next')))['tasks']
    for other in (native(trigger='schedule'), native(occurrence=''), native(agent='')):
        with pytest.raises(ValueError):
            await call('create_task', params, other)
    await c.call('routine', confirmed=True, error=True)


async def test_preview_matches_member_and_context_is_bounded():
    c, call, team = await tool_client()
    b = await c.call('team', **dict(team, instructions='Directive' * 132))
    plugin = c.page.plugin
    preview = await plugin.handle('POST', '/preview', dict(team=team['id'], agent='writer'))
    assert 'Author' in preview['context'] and len(preview['context']) <= 1200
    assert preview['role'] == 'Author' and preview['instructions'] == b['teams'][0]['instructions']
    with pytest.raises(ValueError):
        await plugin.handle('POST', '/preview', dict(team=team['id'], agent='unrelated'))


async def test_stopped_first_chat_submission_cannot_expose_a_board_run():
    from test_board import caller

    c, call, t = await tool_client()
    c.page.plugin.get_config = lambda: dict(max_concurrent=1)
    card = (await c.call('board'))['cards'][0]
    await c.call('dispatch', id=card['id'], agent='writer')
    task = await call('create_task', new_card(t), caller())
    lookup = dict(task=task['task'])
    assert (await call('dispatch_task', dict(lookup, target='writer'), caller()))['state'] == 'queued'
    b = await c.call('board')
    key = b['cards'][0]['id']
    await c.call('stop', id=key)
    c.host.finish()
    await c.call('sync')
    await c.call('dispatch', id=key, agent='writer')
    c.host.finish(output='Board result only')
    await c.call('sync')
    assert 'output' not in await call('get_task', lookup, caller())


async def test_unrelated_team_rules_and_tools_are_not_merged():
    c, call, t = await tool_client()
    await c.call('team', name='Another', instructions='Unrelated rule', leader='lead', members=t['members'])
    preview = await c.page.plugin.handle('POST', '/preview', {'team': t['id'], 'agent': 'writer'})
    assert 'Unrelated rule' not in preview['context'] and 'Cite sources' not in preview['context']
    assert 'agent_team_dispatch_task' not in preview['context']
    assert 'Cite sources' in preview['instructions']


async def test_missing_handoff_recipient_goes_back_to_leader():
    c, flow = await start()
    c.host.agents[:] = [a for a in c.host.agents if a['uuid'] != 'editor']
    complete_job(c, flow['steps'][0], {'output': 'Page', 'handoff': {'member': 'm2', 'task': 'Review'}})
    await c.call('sync')
    flow = (await c.call('sync'))['cards'][0]['flow']
    assert flow['reviews'][0]['escalation'] == 'member_unavailable'
    complete_job(c, flow['reviews'][0], {'decision': 'assign', 'step': 2, 'member': 'm1', 'task': 'Proofread'})
    flow = (await c.call('sync'))['cards'][0]['flow']
    assert flow['steps'][1]['state'] == 'running' and flow['steps'][1]['member']['id'] == 'writer'


async def test_mode_switch_preserves_queued_and_running_work():
    c = Client()
    c.page.plugin.get_config = lambda: dict(max_concurrent=1)
    first = await prepare_team(c)
    team = (await c.call('board'))['teams'][0]
    key = team['id']
    await c.call('collaboration', id=key, collaboration='bad', error=True)
    await c.call('collaboration', id=key, collaboration='direct', revision=-1, error=True)
    await c.call('dispatch', id=first, agent='writer')
    second = (await c.call('card', team=key, title='Second', brief='Details'))['cards'][0]['id']
    await c.call('coordinate', id=second, confirmed=True)
    b = await c.call('collaboration', id=key, collaboration='direct', name='Ignored')
    assert b['teams'][0] == dict(team, collaboration='direct')
    assert len(c.host.tasks) == 1
    c.host.finish()
    b = await c.call('sync')
    assert b['cards'][0]['flow']['collaboration'] == 'leader'
    third = (await c.call('card', team=key, title='Third', brief='More'))['cards'][0]['id']
    await c.call('coordinate', id=third, confirmed=True)
    b = await c.call('collaboration', id=key, collaboration='leader')
    assert b['teams'][0] == team
    assert b['cards'][1]['flow']['collaboration'] == 'leader'
    assert len(c.host.tasks) == 2


@pytest.mark.parametrize('missing', ['lead', 'writer'])
async def test_missing_agent_stops_new_team_dispatch_and_preserves_cards(missing):
    c = Client()
    key = await prepare_team(c)
    before = await c.call('board')
    team = before['teams'][0]
    c.host.agents[:] = [a for a in c.host.agents if a['uuid'] != missing]
    error = await c.call('coordinate', id=key, confirmed=True, error=True)
    assert 'Edit the team' in error
    await c.call('dispatch', id=key, agent=missing, error=True)
    await c.call('team', **team, error=True)
    assert not c.host.tasks and await c.call('board') == before
    await c.call('team', **dict(team, leader='editor', members=[m for m in team['members'] if m['id'] != missing]))
    await c.call('coordinate', id=key, confirmed=True)
    assert len(c.host.tasks) == 1


async def test_team_member_deleted_during_queue_never_launches_or_reroutes():
    c = Client()
    c.page.plugin.get_config = lambda: dict(max_concurrent=1)
    first = await prepare_team(c)
    team = (await c.call('board'))['teams'][0]
    await c.call('dispatch', id=first, agent='writer')
    second = (await c.call('card', team=team['id'], title='Two', brief='Second'))['cards'][0]['id']
    await c.call('coordinate', id=second, confirmed=True)
    c.host.agents[:] = [a for a in c.host.agents if a['uuid'] != 'editor']
    c.host.finish()
    b = await c.call('sync')
    assert b['cards'][0]['feedback_reason'] == 'queued_target_unavailable'
    assert b['cards'][1]['state'] == 'done'
    assert len(c.host.tasks) == 1


async def test_task_scope_is_stable_across_submissions_and_rejects_changed_receipt():
    c = Client()
    key = await prepare_team(c)
    await c.call('dispatch', id=key, agent='writer')
    first = next(iter(c.host.tasks.values()))['action_spec']
    assert first['sandbox_scope'] == 'task:' + key
    assert set(first['requested_tools']) == {'exec', 'read', 'write', 'edit', 'glob', 'grep'}
    c.host.finish()
    await c.call('sync')
    await c.call('status', id=key, state='in_progress')
    await c.call('properties', id=key, project='Ledger', sandbox_mode='project', error=True)
    await c.call('dispatch', id=key, agent='editor')
    second = list(c.host.tasks.values())[-1]['action_spec']
    assert first['sandbox_scope'] == second['sandbox_scope']
    ref = c.host.finish()
    c.host.runs[ref]['run_id'] = 'another-task'
    board = await c.call('sync')
    assert board['unavailable'] == [key]
    assert board['cards'][0]['state'] == 'running'
    assert 'output' not in board['cards'][0]['attempts'][-1]


async def test_project_sandbox_is_explicit_and_does_not_follow_a_project_label_alone():
    c = Client()
    await c.call('card', title='Missing', brief='x', sandbox_mode='project', error=True)
    await c.call('card', title='Bad mode', brief='x', sandbox_mode='global', error=True)
    scopes = []
    for number, mode in enumerate(('project', 'project', 'task', 'task')):
        b = await c.call('card', title=str(number), brief='audit', project='Ledger', sandbox_mode=mode)
        key = b['cards'][0]['id']
        await c.call('dispatch', id=key, agent='writer')
        scopes.append(list(c.host.tasks.values())[-1]['action_spec']['sandbox_scope'])
        c.host.finish()
        await c.call('sync')
        if mode == 'project':
            await c.call('properties', id=key, project='Other', error=True)
    assert scopes[0].startswith('project:') and scopes[0] == scopes[1]
    assert len(set(scopes)) == 3


async def test_every_coordinated_step_uses_the_parent_card_sandbox():
    c, flow = await start()
    key = (await c.call('board'))['cards'][0]['id']
    complete_job(c, flow['steps'][0], {'output': 'Draft', 'handoff': {'member': 'm2', 'task': 'Check'}})
    await c.call('sync')
    assert len(c.host.tasks) == 3
    assert {item['action_spec']['sandbox_scope'] for item in c.host.tasks.values()} == {'task:' + key}


async def test_member_workspaces_follow_the_approved_agent_through_handoff_and_review():
    c = Client()
    key = await prepare_team(c)
    team = (await c.call('board'))['teams'][0]
    await c.call('team', **dict(team, collaboration='direct'))
    await c.call('properties', id=key, sandbox_mode='member')
    board = await c.call('coordinate', id=key, confirmed=True)
    complete_job(c, board['cards'][0]['flow']['planner'], {'steps': [{'member': 'm1', 'task': 'Draft'}]})
    flow = (await c.call('sync'))['cards'][0]['flow']
    complete_job(c, flow['steps'][0], {'output': 'Draft', 'handoff': {'member': 'm2', 'task': 'Check'}})
    flow = (await c.call('sync'))['cards'][0]['flow']
    complete_job(c, flow['steps'][1], 'Checked')
    flow = (await c.call('sync'))['cards'][0]['flow']
    complete_job(c, flow['reviews'][0], {'decision': 'ready', 'summary': 'Ready'})
    assert (await c.call('sync'))['cards'][0]['state'] == 'done'
    specs = [item['action_spec'] for item in c.host.tasks.values()]
    assert [item['agent_uuid'] for item in specs] == ['lead', 'writer', 'editor', 'lead']
    assert all('Each Agent has its own temporary /workspace' in item['prompt_template'] for item in specs)
    assert 'Draft' in specs[2]['prompt_template']
    scopes = [item['sandbox_scope'] for item in specs]
    assert scopes[0] == scopes[3] and len(set(scopes)) == 3
    assert all(scope.startswith('member:') and len(scope) <= 128 for scope in scopes)
    await c.call('properties', id=key, sandbox_mode='task', error=True)


async def test_member_workspaces_survive_reload_and_reject_a_different_members_receipt():
    c = Client()
    key = await prepare_team(c)
    team = (await c.call('board'))['teams'][0]
    await c.call('properties', id=key, sandbox_mode='member')

    async def dispatch(card_id, agent):
        await c.call('dispatch', id=card_id, agent=agent, sandbox_scope='task:forged', sandbox_mode='project')
        return list(c.host.tasks.values())[-1]['action_spec']

    first = await dispatch(key, 'writer')
    c.host.finish()
    c = Client(c.host)
    await c.call('sync')
    await c.call('status', id=key, state='todo')
    again = await dispatch(key, 'writer')
    assert first['sandbox_scope'] == again['sandbox_scope'] != 'task:forged'
    c.host.finish()
    await c.call('sync')
    await c.call('status', id=key, state='todo')
    other = await dispatch(key, 'editor')
    assert other['sandbox_scope'] != first['sandbox_scope']
    ref = c.host.finish()
    c.host.runs[ref]['run_id'] = next(iter(c.host.runs.values()))['run_id']
    board = await c.call('sync')
    assert board['unavailable'] == [key]
    assert 'output' not in board['cards'][0]['attempts'][-1]
    board = await c.call('card', title='Two', brief='Next task', team=team['id'], sandbox_mode='member')
    another = await dispatch(board['cards'][0]['id'], 'writer')
    assert another['sandbox_scope'] != first['sandbox_scope']


async def test_workflows_cannot_silently_share_a_member_workspace():
    c, _, key = await flow_client()
    await c.call('properties', id=key, sandbox_mode='member', error=True)
    workflow = dict(workflow_id='wf', workflow_version='v1')
    await c.call('card', title='W', brief='b', sandbox_mode='member', **workflow, error=True)
    await c.call('properties', id=key, workflow_id='', sandbox_mode='member')
    await c.call('properties', id=key, **workflow, error=True)
    assert not c.host.tasks
