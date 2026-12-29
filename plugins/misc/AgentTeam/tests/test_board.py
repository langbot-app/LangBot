"""Exercise the same Page request boundary used by the WebUI."""

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from langbot_plugin.api.definition.components.page import PageRequest

PLUGIN = Path(__file__).resolve().parents[1]
# Avoid resolving the repository's main.py when running from the monorepo.
with patch.object(sys, 'path', [str(PLUGIN), *sys.path]):
    module = runpy.run_path(str(PLUGIN / 'main.py'))
    AgentTeam, KEY = module['AgentTeam'], module['KEY']
    TeamBoard = runpy.run_path(str(PLUGIN / 'components/pages/board/board.py'))['TeamBoard']

pytestmark = pytest.mark.asyncio


def ok(value):
    return {'ok': True, 'result': value}


class Host:
    def __init__(self):
        self.storage = {}
        self.tasks = {}
        self.runs = {}
        self.agents = [
            {'kind': 'agent', 'uuid': name, 'name': name, 'config': {'private': True}} for name in ('writer', 'editor')
        ] + [{'kind': 'pipeline', 'uuid': 'chat', 'name': 'Chat'}]
        self.schedule = SimpleNamespace(
            create=AsyncMock(side_effect=self.create),
            runs=AsyncMock(side_effect=lambda schedule_uuid, limit: ok(self.runs.get(schedule_uuid, []))),
            get=AsyncMock(side_effect=lambda schedule_uuid: ok(self.tasks.get(schedule_uuid))),
            archive=AsyncMock(return_value=ok({})),
        )
        self.workspace = SimpleNamespace(
            agent=SimpleNamespace(list=AsyncMock(return_value=ok(self.agents))),
            schedule=self.schedule,
            call=AsyncMock(side_effect=self.delegate),
        )

    def delegate(self, operation, *, request_id, action_spec=None, timeout_seconds=None):
        if operation == 'agent.delegation.submit':
            assert timeout_seconds == 900
            if request_id not in self.tasks:
                self.tasks[request_id] = {'action_spec': deepcopy(action_spec)}
                self.runs[request_id] = {'run_id': uuid4().hex, 'status': 'queued'}
            assert self.tasks[request_id]['action_spec'] == action_spec
        else:
            assert operation == 'agent.delegation.receipt' and action_spec is None
            if request_id not in self.runs:
                return {'ok': False, 'error': {'code': 'resource_not_found'}}
        return ok(deepcopy(self.runs[request_id]))

    def create(self, schedule_data):
        key = uuid4().hex
        self.tasks[key] = dict(schedule_data, uuid=key, status='active', enabled=True)
        return ok(self.tasks[key])

    def finish(self, status='completed', output='Draft', *, key=None):
        key = key or next(reversed(self.tasks))
        if key in self.runs and isinstance(self.runs[key], dict):
            self.runs[key].update(status=status, result_summary=output)
            return key
        self.tasks[key].update(status='completed', enabled=False)
        self.runs[key] = [{'uuid': 'run', 'status': status, 'result_summary': output, 'trigger_source': 'schedule'}]
        return key


class Installation(AgentTeam):
    def __init__(self, host):
        super().__init__()
        self.host = host

    @property
    def workspace(self):
        return self.host.workspace

    async def get_plugin_storage_keys(self):
        return list(self.host.storage)

    async def get_plugin_storage(self, key):
        return self.host.storage[key]

    async def set_plugin_storage(self, key, value):
        self.host.storage[key] = value


class Client:
    def __init__(self, host=None):
        self.host = host or Host()
        self.page = TeamBoard()
        self.page.plugin = Installation(self.host)
        self.revision = 0

    async def call(self, endpoint, *, error=False, **body):
        fetch = endpoint in ('board', 'agents')
        data = None if fetch else {'revision': self.revision, **body}
        response = await self.page.handle_api(
            PageRequest(endpoint='/' + endpoint, method='GET' if fetch else 'POST', body=data)
        )
        if error:
            assert response.error
            return response.error
        assert not response.error, response.error
        if endpoint != 'agents':
            self.revision = response.data['revision']
        return deepcopy(response.data)

    async def setup(self):
        board = await self.call(
            'team',
            name='Research',
            leader='editor',
            members=[{'id': 'writer', 'role': 'Author'}, {'id': 'editor', 'role': 'Reviewer'}],
        )
        board = await self.call('card', team=board['teams'][0]['id'], title='Intro', brief='Write a short opening')
        return board['cards'][0]['id']

    async def legacy(self, agent='writer', *, pending=False):
        """Load an in-flight Agent assignment created before the plugin upgrade."""
        board = await self.page.plugin.load()
        card = board['cards'][0]
        member = next(m for m in board['teams'][0]['members'] if m['id'] == agent)
        attempt = dict(ref=uuid4().hex, member=member, sandbox_scope='task:' + card['id'], status='submitting')
        card.update(state='submitting', attempts=[attempt], owner=agent)
        if not pending:
            task = self.host.create(
                {
                    'name': 'AgentTeam / ' + attempt['ref'],
                    'schedule_type': 'once',
                    'action_spec': {'type': 'agent', 'agent_uuid': agent, 'sandbox_scope': attempt['sandbox_scope']},
                }
            )['result']
            attempt.update(schedule=task['uuid'], status='queued')
            card['state'] = 'running'
        await self.page.plugin.save(board)
        self.revision = board['revision']


async def test_scope_and_missing_or_duplicate_agents():
    a, b = Client(), Client()
    assert await a.call('agents') == [{'id': name, 'name': name} for name in ('writer', 'editor')]
    key = await a.setup()
    assert not (await b.call('board'))['teams']
    await b.call('dispatch', id=key, agent='writer', error=True)
    await a.call('team', name='Team', members=[{'id': 'writer', 'role': 'A'}] * 2, error=True)
    await a.call('team', name='Team', members=[{'id': 'chat', 'role': 'A'}], error=True)
    a.host.agents.pop(0)
    await a.call('dispatch', id=key, agent='writer', error=True)
    a.host.schedule.create.assert_not_called()
    a.host.workspace.call.assert_not_called()


async def test_completion_handoff_and_restart():
    c = Client()
    key = await c.setup()
    await c.call('dispatch', id=key, agent='writer')
    await c.call('remove', id=key, error=True)
    c = Client(c.host)
    board = await c.call('sync')
    assert board['cards'][0]['state'] == 'running'
    original = c.host.finish()
    board = await c.call('sync')
    assert board['cards'][0]['state'] == 'done'
    attempt = board['cards'][0]['attempts'][0]
    assert attempt['agent_run'] == c.host.runs[original]['run_id'] and 'schedule' not in attempt
    c.host.schedule.create.assert_not_awaited()
    c.host.schedule.archive.assert_not_awaited()
    c.host.schedule.runs.assert_not_awaited()
    await c.call('status', id=key, state='in_progress')
    await c.call('dispatch', id=key, agent='editor', note='Fact check', include_previous=True)
    prompt = c.host.workspace.call.call_args.kwargs['action_spec']['prompt_template']
    assert 'Draft' in prompt and 'Reviewer' in prompt and 'Fact check' in prompt
    c.host.finish(output='Approved')
    done = await c.call('sync')
    assert done['cards'][0]['state'] == 'done'
    assert [r['output'] for r in done['cards'][0]['attempts']] == ['Draft', 'Approved']
    await c.call('dispatch', id=key, agent='editor', error=True)
    assert not (await c.call('remove', id=key))['cards']


async def test_duplicate_click_is_not_dispatched_twice():
    c = Client()
    key = await c.setup()
    data = {'revision': c.revision, 'id': key, 'agent': 'writer'}
    req = PageRequest(endpoint='/dispatch', method='POST', body=data)
    replies = await asyncio.gather(*(c.page.handle_api(req) for _ in range(2)))
    assert sum(r.error is None for r in replies) == 1
    c.host.workspace.call.assert_awaited_once()
    c.host.schedule.create.assert_not_awaited()


async def test_lost_response_reconnect_without_resubmitting():
    c = Client()
    key = await c.setup()

    def lose(*args, **kwargs):
        c.host.delegate(*args, **kwargs)
        return {'ok': False, 'error': {'code': 'execution_failed'}}

    c.host.workspace.call.side_effect = lose
    await c.call('dispatch', id=key, agent='editor', error=True)
    c = Client(c.host)
    c.host.workspace.call.side_effect = c.host.delegate
    board = await c.call('board')
    assert board['cards'][0]['state'] == 'running' and '_dispatch' not in str(board)
    await c.call('dispatch', id=key, agent='editor', error=True)
    await c.call('reconcile', id=key, schedule='another', error=True)
    await c.call('unlinked', id=key, confirmed=True, error=True)
    ref = c.host.finish('cancelled')
    card = (await c.call('sync'))['cards'][0]
    assert card['state'] == 'failed' and card['attempts'][0]['agent_run'] == c.host.runs[ref]['run_id']
    assert '_dispatch' not in json.loads(c.host.storage[KEY])['cards'][0]['attempts'][0]
    assert [call.args[0] for call in c.host.workspace.call.await_args_list] == [
        'agent.delegation.submit',
        'agent.delegation.receipt',
    ]
    await c.call('dispatch', id=key, agent='editor')
    assert len(c.host.tasks) == 2 and next(reversed(c.host.tasks)) != ref
    c.host.schedule.create.assert_not_awaited()


async def test_archive_failure_never_loses_result_or_repeats_run():
    c = Client()
    key = await c.setup()
    await c.legacy()
    c.host.finish(output='a' * 4001)
    c.host.schedule.archive.side_effect = [TimeoutError(), ok({})]
    board = await c.call('sync')
    assert board['unavailable'] == [key]
    assert board['cards'][0]['state'] == 'done'
    assert board['cards'][0]['attempts'][0]['truncated']
    c = Client(c.host)
    assert not (await c.call('sync'))['unavailable']
    c.host.schedule.archive.assert_awaited_with(schedule_uuid=next(iter(c.host.tasks)))
    c.host.workspace.call.assert_not_awaited()
    await c.call('status', id=key, state='todo')
    await c.call('dispatch', id=key, agent='editor')
    prompt = c.host.workspace.call.call_args.kwargs['action_spec']['prompt_template']
    assert 'aaaa' not in prompt
    c.host.schedule.create.assert_not_awaited()


async def test_changed_task_is_never_archived():
    c = Client()
    await c.setup()
    await c.legacy()
    schedule = c.host.finish()
    c.host.tasks[schedule]['name'] = 'other'
    assert (await c.call('sync'))['cards'][0]['state'] == 'failed'
    c.host.schedule.archive.assert_not_called()


async def test_grant_failure_and_malformed_storage():
    c = Client()
    key = await c.setup()
    c.host.workspace.call.side_effect = None
    c.host.workspace.call.return_value = {'ok': False, 'error': {'code': 'permission_denied'}}
    board = await c.call('dispatch', id=key, agent='writer')
    assert board['cards'][0]['attempts'][0]['reason'] == 'permission_denied'
    assert json.loads(c.host.storage[KEY])['cards'][0]['state'] == 'failed'
    c.host.schedule.create.assert_not_awaited()
    c.host.storage[KEY] = b'{'
    await c.call('board', error=True)
    assert c.host.storage[KEY] == b'{'


async def test_ignore_manual_trigger_and_recover_missing_acknowledgement():
    c = Client()
    key = await c.setup()
    await c.legacy(pending=True)
    await c.call('board')
    await c.call('unlinked', id=key, error=True)
    await c.call('unlinked', id=key, confirmed=True)
    c.host.workspace.call.assert_not_awaited()
    await c.legacy()
    schedule = c.host.finish(output='Assigned')
    c.host.runs[schedule].insert(
        0,
        {
            'trigger_source': 'manual',
            'result_summary': 'Unrelated',
            'uuid': 'other',
            'status': 'completed',
        },
    )
    card = (await c.call('sync'))['cards'][0]
    assert card['attempts'][-1]['output'] == 'Assigned'
    assert card['attempts'][-1]['run'] == 'run'


async def prepare_team(client):
    key = await client.setup()
    client.host.agents.append({'kind': 'agent', 'uuid': 'lead', 'name': 'Leader'})
    t = (await client.call('board'))['teams'][0]
    await client.call(
        'team',
        id=t['id'],
        name=t['name'],
        leader='lead',
        instructions='Cite sources.',
        members=[*t['members'], {'id': 'lead', 'role': 'Coordinator'}],
    )
    return key


def complete_job(client, job, output, status='completed'):
    key = job['attempts'][-1]['ref']
    client.host.finish(status, json.dumps(output) if isinstance(output, dict) else output, key=key)


async def test_rebuilding_a_dependent_step_drops_its_previous_revision_context():
    c = Client()
    c.page.plugin.get_config = lambda: {'max_revisions': 2}
    key = await prepare_team(c)
    board = await c.call('coordinate', id=key, confirmed=True)

    async def finish(job, output):
        complete_job(c, job, output)
        return (await c.call('sync'))['cards'][0]['flow']

    def payload(job):
        spec = c.host.tasks[job['attempts'][-1]['ref']]['action_spec']
        return json.loads(spec['prompt_template'].splitlines()[-1])

    steps = [{'member': 'm1', 'task': 'Get price'}, {'member': 'm2', 'task': 'Report price', 'after': [1]}]
    flow = await finish(board['cards'][0]['flow']['planner'], {'steps': steps})
    flow = await finish(flow['steps'][0], 'EUR10')
    flow = await finish(flow['reviews'][-1], {'decision': 'continue'})
    flow = await finish(flow['steps'][1], 'Price 10')
    flow = await finish(flow['reviews'][-1], {'decision': 'revise', 'step': 2, 'summary': 'Use exactly EUR10'})
    correction = payload(flow['steps'][1])
    assert (correction['feedback'], correction['prior']) == ('Use exactly EUR10', 'Price 10')
    flow = await finish(flow['steps'][1], 'Report EUR10')

    flow = await finish(flow['reviews'][-1], {'decision': 'revise', 'step': 1, 'summary': 'Refresh price'})
    flow = await finish(flow['steps'][0], 'EUR12')
    flow = await finish(flow['reviews'][-1], {'decision': 'continue'})
    report = flow['steps'][1]
    rebuilt = payload(report)
    assert rebuilt['inputs'] == [{'step': 1, 'output': 'EUR12'}]
    assert 'feedback' not in rebuilt and 'prior' not in rebuilt
    assert report['attempts'][1]['output'] == 'Report EUR10'
    flow = await finish(report, 'Report EUR12')
    assert [r['output'] for r in payload(flow['reviews'][-1])['results']] == ['EUR12', 'Report EUR12']


async def test_parallel_steps_retry_closure_and_escalation():
    c = Client()
    key = await prepare_team(c)
    await c.call('coordinate', id=key, error=True)
    assert not c.host.tasks
    start = await c.call('coordinate', id=key, confirmed=True)
    await c.call('coordinate', id=key, confirmed=True, error=True)
    assert len(c.host.tasks) == 1
    flow = start['cards'][0]['flow']
    assert flow['phase'] == 'planning'
    plan = next(iter(c.host.tasks.values()))['action_spec']
    assert plan['agent_uuid'] == 'lead'
    assert 'Cite sources.' in plan['prompt_template']
    brief = json.loads(plan['prompt_template'].splitlines()[-1])
    assert (brief['team'], brief['task_number'], brief['self'], brief['position']) == (
        'Research',
        'AT-001',
        'Leader',
        'leader',
    )
    assert set(brief['roster']) == {'m1', 'm2'}
    complete_job(
        c,
        flow['planner'],
        {
            'steps': [
                {'member': 'm1', 'task': 'Write'},
                {'member': 'm2', 'task': 'Research'},
                {'member': 'm1', 'task': 'Combine', 'after': [1, 2]},
            ]
        },
    )
    board = await c.call('sync')
    steps = board['cards'][0]['flow']['steps']
    assert [s['state'] for s in steps] == ['running', 'running', 'waiting']
    await c.call('team', id=board['teams'][0]['id'], name='Danger', members=board['teams'][0]['members'], error=True)
    complete_job(c, steps[0], 'draft')
    await c.call('sync')
    assert len(c.host.tasks) == 3
    complete_job(c, steps[1], 'research')
    c = Client(c.host)
    board = await c.call('sync')
    check = board['cards'][0]['flow']['reviews'][-1]
    assert check['checkpoint']
    complete_job(c, check, {'decision': 'continue'})
    board = await c.call('sync')
    combine = board['cards'][0]['flow']['steps'][2]
    request = c.host.tasks[combine['attempts'][0]['ref']]['action_spec']
    assert [i['output'] for i in json.loads(request['prompt_template'].splitlines()[-1])['inputs']] == [
        'draft',
        'research',
    ]
    complete_job(c, combine, 'combined')
    review = (await c.call('sync'))['cards'][0]['flow']['reviews'][-1]
    decision = {'decision': 'revise', 'step': 1, 'summary': 'More detail'}
    complete_job(c, review, decision)
    steps = (await c.call('sync'))['cards'][0]['flow']['steps']
    assert [s['state'] for s in steps] == ['running', 'review', 'waiting']
    complete_job(c, steps[0], 'revised')
    check = (await c.call('sync'))['cards'][0]['flow']['reviews'][-1]
    assert check['checkpoint']
    complete_job(c, check, {'decision': 'continue'})
    steps = (await c.call('sync'))['cards'][0]['flow']['steps']
    assert [len(s['attempts']) for s in steps] == [2, 1, 2]
    complete_job(c, steps[2], 'combined v2')
    review = (await c.call('sync'))['cards'][0]['flow']['reviews'][-1]
    complete_job(c, review, decision)
    card = (await c.call('sync'))['cards'][0]
    assert card['state'] == 'failed'
    assert card['flow']['reason'] == 'revision_limit'
    assert len(c.host.tasks) == 10
    await c.call('sync')
    assert len(c.host.tasks) == 10


@pytest.mark.parametrize(
    ('reply', 'reason'),
    [
        ('free text', 'invalid_leader_json'),
        ('[]', 'invalid_leader_json'),
        ({'decision': 'human', 'summary': 'Which client?'}, 'leader_requested_help'),
        ({'steps': [{'member': 'lead', 'task': 'X'}]}, 'unknown_member'),
        ({'steps': [{'member': 'm1', 'task': 'X', 'after': [1]}]}, 'invalid_dependency'),
        ({'steps': [{'member': 'm1', 'task': 'X', 'after': [True]}]}, 'invalid_dependency'),
        ({'steps': [{'member': 'm1', 'task': 'X'}] * 5}, 'invalid_step_count'),
        ('a' * 4001, 'leader_output_truncated'),
    ],
)
async def test_reject_invalid_plan_before_any_worker_runs(reply, reason):
    c = Client()
    key = await prepare_team(c)
    board = await c.call('coordinate', id=key, confirmed=True)
    complete_job(c, board['cards'][0]['flow']['planner'], reply)
    parent = (await c.call('sync'))['cards'][0]
    assert parent['flow']['reason'] == reason and parent['state'] == 'failed'
    assert not parent['flow']['steps']
    assert len(c.host.tasks) == 1


async def test_stop_drains_active_work_and_does_not_start_followups():
    c = Client()
    key = await prepare_team(c)
    board = await c.call('coordinate', id=key, confirmed=True)
    complete_job(
        c,
        board['cards'][0]['flow']['planner'],
        {'steps': [{'member': 'm1', 'task': 'A'}, {'member': 'm1', 'task': 'B'}]},
    )
    steps = (await c.call('sync'))['cards'][0]['flow']['steps']
    assert [s['state'] for s in steps] == ['running', 'waiting']
    await c.call('stop', id=key)
    complete_job(c, steps[0], 'done')
    parent = (await c.call('sync'))['cards'][0]
    assert parent['flow']['phase'] == 'human'
    assert parent['flow']['steps'][1]['state'] == 'skipped'
    assert len(c.host.tasks) == 2


async def test_unknown_receipt_is_not_automatically_replayed():
    c = Client()
    key = await prepare_team(c)

    def timeout(*args, **kwargs):
        c.host.delegate(*args, **kwargs)
        raise TimeoutError

    c.host.workspace.call.side_effect = timeout
    await c.call('coordinate', id=key, confirmed=True, error=True)
    c = Client(c.host)
    c.host.workspace.call.side_effect = c.host.delegate
    await c.call('sync')
    await c.call('sync')
    assert len(c.host.tasks) == 1
    await c.call('reconcile', id=key, job='plan', schedule=next(iter(c.host.tasks)), error=True)
    c.host.finish('failed')
    assert (await c.call('sync'))['cards'][0]['flow']['reason'] == 'run_failed'
    assert len(c.host.tasks) == 1


async def test_stable_numbers_comments_and_ownership():
    c = Client()
    key = await c.setup()
    b = await c.call('board')
    assert b['cards'][0]['number'] == 1
    await c.call('comment', id=key, text='@editor this is a note')
    await c.call('comment', id=key, text='does not exist', step='foo', error=True)
    await c.call('properties', id=key, owner='chat', error=True)
    await c.call('properties', id=key, owner='writer', project='Roadmap')
    assert not c.host.tasks
    other = Client(c.host)
    old = (await other.call('board'))['cards'][0]
    assert old['comments'][0]['text'] == '@editor this is a note'
    assert old['owner'] == 'writer' and old['number'] == 1
    team = old['team']
    new = await other.call('card', team=team, title='Other', brief='other')
    await other.call('remove', id=new['cards'][0]['id'])
    b = await other.call('card', team=team, title='Third', brief='third')
    assert [x['number'] for x in b['cards']] == [3, 1]
    await c.call('comment', id=key, text='stale', error=True)


async def test_parent_completes_even_with_an_unfinished_child():
    c = Client()
    key = await c.setup()
    t = (await c.call('board'))['teams'][0]
    b = await c.call('team', name='Another', leader='writer', members=t['members'])
    assert len(b['teams']) == 2
    b = await c.call('card', team=t['id'], title='child', brief='check', parent=key, owner='writer')
    child = b['cards'][0]['id']
    await c.call('card', team=t['id'], title='nested', brief='extra', parent=child, error=True)
    await c.call('remove', id=key, error=True)
    b = await c.call('properties', id=key, project='Release', owner='editor')
    assert b['cards'][0]['project'] == 'Release'
    for target in [key, child]:
        await c.call('dispatch', id=target, agent='writer', note='Make a plan')
        await c.call('properties', id=target, owner='editor', error=True)
        c.host.finish()
        b = await c.call('sync')
        if target == key:
            assert b['cards'][1]['state'] == 'done'
            assert b['cards'][0]['state'] == 'todo'
    assert all(x['completed_at'] and x['state'] == 'done' for x in b['cards'])
    await c.call('card', team=t['id'], title='child', brief='after completion', parent=key, error=True)


async def test_step_discussion_is_not_a_run_instruction():
    c = Client()
    key = await prepare_team(c)
    b = await c.call('coordinate', id=key, confirmed=True)
    complete_job(c, b['cards'][0]['flow']['planner'], {'steps': [{'member': 'm1', 'task': 'Check'}]})
    b = await c.call('sync')
    await c.call('comment', id=key, text='Review this detail', step='1')
    assert len(c.host.tasks) == 2
    complete_job(c, b['cards'][0]['flow']['steps'][0], 'Answer')
    b = await c.call('sync')
    assert b['cards'][0]['comments'][0]['step'] == '1'
    assert 'Review this detail' not in c.host.workspace.call.call_args.kwargs['action_spec']['prompt_template']


def caller(sender='alice', room='chat', bot='bot'):
    return SimpleNamespace(
        sender_id=sender, launcher_type=SimpleNamespace(value='group'), launcher_id=room, bot_uuid=bot
    )


async def tool_client():
    client = Client()
    await prepare_team(client)
    team = (await client.call('board'))['teams'][0]
    call = client.page.plugin.call_team_tool
    assert (await call('list_teams', {}, caller()))['teams']
    return client, call, team


def new_card(team):
    return {'team': team['id'], 'title': 'Work', 'brief': 'Draft a memo', 'request_id': 'one'}


async def test_tool_roster_scope_and_discovery():
    client, call, team = await tool_client()
    roster = await call('list_teams', {}, caller())
    assert roster['teams'][0]['leader'] == 'lead'
    assert 'instructions' not in roster['teams'][0]
    assert not (await call('list_tasks', {}, caller()))['tasks']
    task = (await call('create_task', new_card(team), caller()))['task']
    lookup = {'task': task}
    for other in [caller('bob'), caller(room='other'), caller(bot='other')]:
        assert not (await call('list_tasks', {}, other))['tasks']
        for action in ('get_task', 'comment_task', 'dispatch_task'):
            with pytest.raises(ValueError):
                await call(action, {**lookup, 'text': 'x', 'target': 'writer', 'request_id': 'x'}, other)
    assert (await call('get_task', lookup, caller()))['task'] == task
    assert not client.host.tasks


@pytest.mark.parametrize(
    'session', [caller('scheduler'), caller(room='schedule_123'), caller('schedule:abc'), caller('')]
)
async def test_tool_blocks_scheduler_reentry(session):
    client, call, team = await tool_client()
    with pytest.raises(ValueError):
        await call('create_task', new_card(team), session)
    assert not client.host.tasks


async def test_tools_retry_comments_and_worker_result():
    client, call, team = await tool_client()
    params = new_card(team)
    first, repeat = await asyncio.gather(*(call('create_task', params, caller()) for _ in range(2)))
    assert first == repeat and first['task'] == 'AT-002'
    with pytest.raises(ValueError):
        await call('create_task', dict(params, title='Other'), caller())
    note = {'task': first['task'], 'text': '@writer only a note', 'request_id': 'note'}
    for _ in range(2):
        assert (await call('comment_task', note, caller()))['state'] == 'todo'
    assert not client.host.tasks
    target = {'task': first['task'], 'target': 'writer'}
    with pytest.raises(ValueError):
        await call('dispatch_task', dict(target, target='invalid'), caller())
    await asyncio.gather(*(call('dispatch_task', target, caller()) for _ in range(2)))
    assert len(client.host.tasks) == 1
    with pytest.raises(ValueError):
        await call('dispatch_task', dict(target, target='editor'), caller())
    client.host.finish()
    board = await client.call('sync')
    result = await call('get_task', target, caller())
    assert result['output'] == 'Draft' and result['comments'] == [note['text']]
    assert 'attempts' not in result
    await client.call('status', id=board['cards'][0]['id'], state='todo')
    await client.call('dispatch', id=board['cards'][0]['id'], agent='editor')
    client.host.finish(output='Private review')
    await client.call('sync')
    assert 'output' not in await call('get_task', target, caller())


async def test_tools_team_and_subtask():
    client, call, team = await tool_client()
    params = new_card(team)
    first = await call('create_task', params, caller())
    sub = await call('create_subtask', dict(params, parent=first['task'], request_id='sub'), caller())
    assert sub['parent'] == first['task']
    target = {'task': first['task'], 'target': 'team'}
    await call('dispatch_task', target, caller())
    await call('dispatch_task', target, caller())
    assert len(client.host.tasks) == 1
    spec = next(iter(client.host.tasks.values()))['action_spec']
    assert spec['agent_uuid'] == 'lead' and spec['prompt_template'].startswith('AgentTeam/PLAN')
    assert len((await call('list_tasks', {'state': 'todo'}, caller()))['tasks']) == 1
    with pytest.raises(ValueError):
        await call('accept', target, caller())


async def flow_client():
    client = Client()
    rows = [
        {
            'uuid': 'wf',
            'name': 'Editorial',
            'event_patterns': ['message.received'],
            'step_count': 4,
            'updated_at': 'v1',
        }
    ]
    client.host.workspace.workflow = SimpleNamespace(list=AsyncMock(side_effect=lambda: ok({'workflows': rows})))
    board = await client.call('card', workflow_id='wf', workflow_version='v1', title='Copy', brief='Write a headline')
    return client, rows, board['cards'][0]['id']


async def test_workflow_only_accepts_enabled_message_graph_and_pinned_version():
    client, rows, key = await flow_client()
    for patch in ({'is_enabled': False}, {'event_patterns': ['group.joined']}, {'updated_at': 'v2'}):
        previous = rows[0]
        rows[0] = dict(previous, **patch)
        await client.call('coordinate', id=key, confirmed=True, error=True)
        rows[0] = previous
    await client.call('coordinate', id=key, error=True)
    client.host.schedule.create.assert_not_called()
    rows[0]['is_enabled'] = True  # Older Hosts send an explicit flag.
    await client.call('coordinate', id=key, confirmed=True)
    spec = next(iter(client.host.tasks.values()))['action_spec']
    assert spec == {
        'type': 'workflow',
        'workflow_uuid': 'wf',
        'expected_updated_at': 'v1',
        'sandbox_scope': 'task:' + key,
        'input_text': 'Copy\n\nWrite a headline',
    }
    spec['input_text'] = 'changed after dispatch'
    card = (await client.call('sync'))['cards'][0]
    assert card['state'] == 'failed' and card['attempts'][-1]['reason'] == 'schedule_removed_or_changed'
    client.host.schedule.archive.assert_not_called()


@pytest.mark.parametrize(
    'invalid',
    [
        'unknown',
        '{}',
        '{"workflow_uuid":"other","execution_uuid":"ex","output":"wrong"}',
        '{"workflow_uuid":"wf","execution_uuid":"ex","output":""}',
    ],
)
async def test_incomplete_receipt_needs_explicit_retry(invalid):
    client, _, key = await flow_client()
    await client.call('coordinate', id=key, confirmed=True)
    client.host.finish(output=invalid)
    card = (await client.call('sync'))['cards'][0]
    assert card['state'] == 'failed' and not card['attempts'][0]['output']
    await client.call('coordinate', id=key, confirmed=True)
    client.host.finish(
        output=json.dumps({'workflow_uuid': 'wf', 'execution_uuid': 'e2', 'output': 'Edited', 'steps': []})
    )
    card = (await client.call('sync'))['cards'][0]
    assert card['state'] == 'done' and len(card['attempts']) == 2
    assert card['attempts'][1]['execution'] == 'e2'


async def test_brief_follows_role():
    client = Client()
    key = await prepare_team(client)
    board = await client.call('coordinate', id=key, confirmed=True)
    complete_job(client, board['cards'][0]['flow']['planner'], {'steps': [{'member': 'm1', 'task': 'Draft'}]})
    board = await client.call('sync')

    def brief():
        prompt = client.host.workspace.call.call_args.kwargs['action_spec']['prompt_template']
        return json.loads(prompt.splitlines()[-1])

    assert brief()['position'] == 'member' and 'roster' not in brief() and brief()['leader'] == 'Leader'
    complete_job(client, board['cards'][0]['flow']['steps'][0], 'First draft')
    await client.call('sync')
    assert brief()['position'] == 'leader' and 'roster' in brief() and brief()['results'][0]['member'] == 'writer'


async def notification_team():
    c = Client()
    await prepare_team(c)
    team = (await c.call('board'))['teams'][0]
    await c.call(
        'team',
        **dict(team, overrides=dict(wake_comments=True, notify_chat=True, notice_language='zh')),
    )
    bot = caller()
    bot.host_trigger = 'bot_message'
    plugin = c.page.plugin
    plugin.send_message = AsyncMock(return_value={'message_id': '1'})
    call = plugin.call_team_tool
    params = new_card(team)
    created = await call('create_task', params, bot)
    target = {'task': created['task'], 'target': 'writer', 'target_id': 'wrong', 'bot_uuid': 'wrong'}
    await call('dispatch_task', target, bot)
    return c, bot, plugin, target


async def test_original_chat_receipt_is_consumed_once_even_when_ack_is_lost():
    c, bot, plugin, target = await notification_team()
    assert '_route' not in (await c.call('board'))['cards'][0]
    plugin.send_message.side_effect = TimeoutError()
    c.host.finish(output='Do not disclose')
    await c.call('sync')
    assert (await c.call('sync'))['cards'][0]['notification'] == 'unconfirmed'
    await plugin.call_team_tool('dispatch_task', target, bot)
    await c.call('sync')
    plugin.send_message.assert_awaited_once()
    args = plugin.send_message.call_args.kwargs
    assert args['target_id'] == 'chat' and args['bot_uuid'] == 'bot' and args['target_type'] == 'group'
    assert 'AT-002' in str(args['message_chain']) and 'disclose' not in str(args['message_chain'])
    restarted = Client(c.host)
    restarted.page.plugin.send_message = AsyncMock()
    await restarted.call('sync')
    restarted.page.plugin.send_message.assert_not_awaited()


async def test_notice_ignores_model_supplied_chat_on_webui():
    c, call, team = await tool_client()
    await c.call('board')
    await c.call('team', **dict(team, overrides=dict(notify_chat=True)))
    where = caller()
    item = await call('create_task', new_card(team), where)
    await call(
        'dispatch_task', dict(task=item['task'], target='writer', target_id='evil', host_trigger='bot_message'), where
    )
    assert '_route' not in (await c.page.plugin.load())['cards'][0]


async def test_context_scope_and_bounded_member_feedback():
    import importlib

    with patch.object(sys, 'path', [str(PLUGIN), *sys.path]):
        context = importlib.import_module('collaboration')
    c = Client()
    key = await prepare_team(c)
    b = await c.call('board')
    t = b['teams'][0]
    assert 'Coordinator' in context.role_context(b, 'lead', [])
    b = await c.call('team', **dict(t, overrides=dict(wake_comments=True)))
    assert context.role_context(b, 'unknown', []) == ''
    assert 'Coordinator' in context.role_context(b, 'lead', []) and 'Cite sources' in context.role_context(
        b, 'lead', []
    )
    assert t['id'] not in context.role_context(b, 'lead', [])
    assert t['id'] in context.role_context(b, 'lead', ['agent_team_list_teams'])
    b = await c.call('coordinate', id=key, confirmed=True)
    complete_job(c, b['cards'][0]['flow']['planner'], {'steps': [{'member': 'm1', 'task': 'Draft'}]})
    b = await c.call('sync')
    writer = b['cards'][0]['flow']['steps'][0]
    forged = caller(sender='scheduler', room='schedule_not-this-run')
    forged.host_trigger = 'schedule'
    note = {'task': 'AT-001', 'text': 'check', 'request_id': 'one'}
    for action in ('comment_task', 'create_task', 'list_teams'):
        with pytest.raises(ValueError):
            await c.page.plugin.call_team_tool(action, note, forged)
    complete_job(c, writer, 'Draft')
    b = await c.call('sync')
    complete_job(c, b['cards'][0]['flow']['reviews'][0], {'decision': 'ready', 'summary': 'Initial'})
    await c.call('sync')
    await c.call('comment', id=key, text='Silent', silent=True)
    assert not (await c.call('sync'))['cards'][0].get('pending_notes')
    for i in range(3):
        await c.call('comment', id=key, text='revise')
        await c.call('comment', id=key, text='check again')
        await c.call('status', id=key, state='todo', error=True)
        b = await c.call('sync')
        assert b['cards'][0]['state'] == 'running'
        a = b['cards'][0]['attempts'][-1]
        assert len(a['followup']) == 2 and a['member']['id'] == 'lead'
        spec = c.host.tasks[a['ref']]['action_spec']
        prompt = spec['prompt_template']
        assert 'AgentTeam/FOLLOWUP/v1' in prompt and 'AT-001' in prompt
        assert spec['retrieval_query'] == b['cards'][0]['title']
        assert 'Silent' not in prompt
        c.host.finish(output='Updated')
        await c.call('sync')
    await c.call('comment', id=key, text='More')
    b = await c.call('sync')
    assert len(b['cards'][0]['attempts']) == 3 and b['cards'][0]['state'] == 'done'


async def test_trace_is_scoped_paged_and_minimal():
    client = Client()
    await client.setup()
    await client.legacy()
    schedule = client.host.finish()
    client.host.runs[schedule][0]['agent_run_id'] = 'linked'
    board = await client.call('sync')
    ref = board['cards'][0]['attempts'][0]['ref']
    runs = client.host.workspace.agent.runs = SimpleNamespace(list=AsyncMock(), events=AsyncMock())
    run = {
        'run_id': 'linked',
        'agent_id': 'writer',
        'event_id': 'schedule:run',
        'usage': {'prompt_tokens': 8, 'raw': 'private'},
    }
    items = [
        {
            'type': 'tool.call.started',
            'sequence': 2,
            'data': {'tool_name': 'demo/read', 'parameters': {'key': 'private'}, 'tool_call_id': 'private'},
        },
        {'type': 'tool.call.completed', 'sequence': 3, 'data': {'tool_call_id': 'private', 'error': 'private'}},
        {'type': 'message.delta', 'sequence': 4, 'data': {'message': 'private'}},
        {'type': 'run.progress', 'sequence': 5, 'data': {'stage': 'private', 'message': 'private', 'progress': 30}},
    ]
    runs.events.return_value = ok({'items': items, 'run': run, 'has_more': True})
    read = client.page.plugin.handle
    for body in (
        {'ref': 'missing'},
        {'ref': ref, 'run_id': 'forged'},
        {'ref': ref, 'after': -1},
        {'ref': ref, 'after': True},
    ):
        with pytest.raises(ValueError):
            await read('POST', '/trace', body)
    runs.events.assert_not_called()
    trace = await read('POST', '/trace', {'ref': ref, 'after': 1})
    assert trace['has_more'] and trace['usage'] == {'prompt_tokens': 8}
    assert 'private' not in json.dumps(trace)
    assert trace['items'][0]['call'] == trace['items'][1]['call']
    assert trace['items'][1]['failed'] and trace['items'][3]['progress'] == 30
    runs.events.assert_awaited_once_with(processor_id='writer', run_id='linked', after_sequence=1)
    runs.list.assert_not_called()
    run['event_id'] = 'schedule:other'
    with pytest.raises(ValueError):
        await read('POST', '/trace', {'ref': ref})
    assert board.pop('unavailable') == []
    assert await client.call('board') == board


async def test_trace_fallback_requires_exact_schedule_event_and_stops():
    client = Client()
    await client.setup()
    await client.legacy()
    client.host.finish()
    board = await client.call('sync')
    ref = board['cards'][0]['attempts'][0]['ref']
    runs = client.host.workspace.agent.runs = SimpleNamespace(list=AsyncMock(), events=AsyncMock())
    other = ok({'items': [{'run_id': 'other', 'event_id': 'schedule:run2'}], 'next_cursor': 11, 'has_more': True})
    runs.list.return_value = other
    read = client.page.plugin.handle
    assert not (await read('POST', '/trace', {'ref': ref}))['items']
    assert runs.list.await_count == 3
    runs.events.assert_not_called()
    run = {'run_id': 'old', 'agent_id': 'writer', 'event_id': 'schedule:run'}
    runs.list.side_effect = [other, ok({'items': [run]})]
    runs.events.return_value = ok({'items': [], 'run': run})
    assert (await read('POST', '/trace', {'ref': ref}))['id'] == 'old'
    runs.list.assert_awaited_with(processor_id='writer', before_id=11)
    runs.events.assert_awaited_once_with(processor_id='writer', run_id='old', after_sequence=None)
