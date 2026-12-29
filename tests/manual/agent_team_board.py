"""Installed Agent Team -> Agent Run -> automatic completion. Run on an isolated Linux dev host.

LANGBOT_PERMISSION_E2E=1 uv run pytest -q tests/manual/agent_team_board.py
"""

from contextlib import closing
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import zipfile

import pytest
import yaml

from tests.integration.api.test_plugin_permission_lifecycle import ROOT, instance, package  # noqa: F401


@pytest.mark.skipif(os.getenv('LANGBOT_PERMISSION_E2E') != '1', reason='Requires disposable Core and Runtime')
@pytest.mark.agent_team_journey
@pytest.mark.contract('team_board')
@pytest.mark.parametrize('instance', ['agent-team'], indirect=True)
def test_agent_team_board(instance, tmp_path: Path):  # noqa: F811
    """Use real plugins, Core, storage, Agent orchestration and a deterministic model-free Runner."""
    plugin = ROOT / 'plugins/misc/AgentTeam'
    prefix = '/api/v1/plugins/huanghuoguoguo/AgentTeam'
    ledger = f'file:{instance.directory}/instance/data/langbot.db?mode=ro'

    def request(url, method='POST', **kwargs):
        response = instance.request('board', method, url, record=False, **kwargs)
        assert response.status_code == 200, response.text
        return response.json()['data']

    def page(action, **body):
        return request(
            prefix + '/page-api',
            json={
                'page_id': 'board',
                'endpoint': '/' + action,
                'method': 'GET' if action in ('board', 'agents', 'workflows') else 'POST',
                'body': body,
            },
        )

    def install(archive):
        with archive.open('rb') as source:
            task = request('/api/v1/plugins/install/local', files={'file': (archive.name, source, 'application/zip')})
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            progress = request('/api/v1/system/tasks/' + str(task['task_id']), 'GET')
            if progress['runtime']['done']:
                assert progress['runtime']['exception'] is None, progress
                return
            time.sleep(0.5)
        pytest.fail('Installation timed out')

    probe = tmp_path / 'probe.zip'
    package(probe, 'team-probe', '0.1.0', [], runner=True)
    with zipfile.ZipFile(probe) as z:
        parts = {key: z.read(key) for key in z.namelist()}
    parts['components/runner/default.py'] = (ROOT / 'tests/manual/fixtures/agent_team_runner.py').read_bytes()
    runner_manifest = yaml.safe_load(parts['manifest.yaml'])
    runner_manifest['spec']['permissions']['capabilities'] = ['plugin_tools']
    parts['manifest.yaml'] = yaml.safe_dump(runner_manifest).encode()
    runner_spec = yaml.safe_load(parts['components/runner/default.yaml'])
    runner_spec['spec']['capabilities']['tool_calling'] = True
    runner_spec['spec']['permissions']['tools'] = ['detail', 'call']
    parts['components/runner/default.yaml'] = yaml.safe_dump(runner_spec).encode()
    with zipfile.ZipFile(probe, 'w') as z:
        for key, content in parts.items():
            z.writestr(key, content)
    install(probe)
    assert instance.change('team-probe', [], confirm=True, capabilities=['plugin_tools']).status_code == 200
    subprocess.run(['lbp', 'build', '--output', str(tmp_path)], cwd=plugin, check=True)
    (archive,) = tmp_path.glob('*.lbpkg')
    install(archive)
    permissions = yaml.safe_load((plugin / 'manifest.yaml').read_text())['spec']['permissions']
    request(prefix + '/permissions', 'PUT', json={**permissions, 'confirm': True})
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        runners = request('/api/v1/operations/agent.metadata', json={})['event_processors']
        runner = next((r['id'] for r in runners if 'team-probe' in str(r)), None)
        if runner:
            break
        time.sleep(0.5)
    else:
        pytest.fail('Probe runner not registered')
    tool_names = sorted(path.stem for path in (plugin / 'components/tools').glob('*.yaml'))
    assert len(tool_names) == 8
    assert not {'agent_team_accept_task', 'agent_team_revise_task'}.intersection(tool_names)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        catalog = request('/api/v1/operations/agent.metadata', json={})['host_tools']
        visible = {x['name'] for x in catalog if x.get('source') == 'plugin'}
        if set(tool_names) <= visible:
            break
        time.sleep(0.5)
    else:
        pytest.fail(f'Missing Agent Team tools: {set(tool_names) - visible}')
    for name in ('Writer', 'Editor', 'Leader', 'Intake'):
        request(
            '/api/v1/operations/agent.create',
            json={
                'agent_data': {
                    'name': name,
                    'config': {
                        'runner': {'id': runner},
                        'runner_config': {runner: {}},
                        'allowed_tools': tool_names
                        if name in ('Intake', 'Leader')
                        else ['agent_team_comment_task']
                        if name == 'Writer'
                        else [],
                    },
                }
            },
        )
    members = [{'id': a['id'], 'role': a['name']} for a in page('agents') if a['name'] in ('Writer', 'Editor')]
    assert len(members) == 2
    # The deterministic plan assigns m1 to the only worker authorized to comment.
    members.sort(key=lambda member: member['role'] != 'Writer')
    # Run two existing Agents as steps. Only the final reply reaches the test conversation.
    roster = {m['role']: m['id'] for m in members}

    def processor(key, role, text):
        return {
            'id': key,
            'name': key,
            'type': 'call',
            'config': {'target_type': 'agent', 'target_uuid': roster[role], 'text': text, 'deliver': 'collect'},
        }

    nodes = [
        {'id': 'start', 'name': 'Start', 'type': 'start', 'config': {'type': 'message'}},
        processor('draft', 'Writer', 'Draft: {{start.text}}'),
        processor('edit', 'Editor', 'Edit: {{draft.text}}'),
        {'id': 'reply', 'name': 'Result', 'type': 'reply', 'config': {'text': '{{edit.text}}'}},
    ]
    graph = {'nodes': nodes, 'edges': [{'from': a['id'], 'to': b['id']} for a, b in zip(nodes, nodes[1:])]}
    created_flow = request(
        '/api/v1/operations/workflow.create',
        json={'workflow_data': {'name': 'Editorial steps', 'graph': graph}},
    )
    run = request(
        '/api/v1/operations/workflow.test',
        json={'workflow_uuid': created_flow['workflow']['uuid'], 'text': 'welcome', 'simulate': False},
    )
    assert run['status'] == 'completed' and run['replies'] == ['EDITED_WELCOME'], run

    # Verify native config updates and inherited/off semantics through the
    # installed worker. A Page reload must never turn a default into an override.
    defaults = {
        field['name']: field['default']
        for field in yaml.safe_load((plugin / 'manifest.yaml').read_text())['spec']['config']
    }

    def configure(values):
        request(prefix + '/config', 'PUT', json=values)
        # Reconfiguration replaces the worker asynchronously. Poll the read
        # endpoint only, never repeat a write after an uncertain response.
        until = time.monotonic() + 30
        while time.monotonic() < until:
            result = instance.request(
                'board',
                'POST',
                prefix + '/page-api',
                record=False,
                json={'page_id': 'board', 'endpoint': '/board', 'method': 'GET', 'body': {}},
            )
            if result.status_code == 200:
                current = result.json()['data']
                if current['settings']['color_mode'] == values['color_mode']:
                    return current
            else:
                assert result.status_code == 400 and 'Plugin not found' in result.text, result.text
            time.sleep(0.5)
        pytest.fail('Configured worker did not become ready')

    configure({**defaults, 'wide': False, 'color_mode': 'neutral', 'notify_chat': True, 'max_calls': 6})
    leader = next(a for a in page('agents') if a['name'] == 'Leader')
    roster_members = members + [{'id': leader['id'], 'role': 'Coordinator'}]
    board = page('project', revision=0, name='Editorial')
    board = page('card', revision=board['revision'], project='Editorial', title='Inbox', brief='No team yet')
    assert board['cards'][0]['team'] == '' and not board['teams']
    board = page('properties', revision=board['revision'], id=board['cards'][0]['id'], owner=members[0]['id'])
    board = page('dispatch', revision=board['revision'], id=board['cards'][0]['id'], agent=members[0]['id'])
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        board = page('board')
        if board['cards'][0]['state'] == 'done':
            break
        time.sleep(0.5)
    assert board['cards'][0]['state'] == 'done', board['cards'][0]
    assert not request('/api/v1/schedules?include_archived=true', 'GET')['schedules']
    board = page('team', revision=board['revision'], name='Editorial', leader=leader['id'], members=roster_members)
    assert board['settings']['color_mode'] == 'neutral' and not board['settings']['wide']
    assert board['settings']['max_calls'] == 6
    assert board['teams'][0]['notify_chat'] and board['teams'][0]['overrides'] == {}
    board = page(
        'team',
        revision=board['revision'],
        id=board['teams'][0]['id'],
        name='Editorial',
        leader=leader['id'],
        members=roster_members,
        overrides={'notify_chat': False},
    )
    assert not board['teams'][0]['notify_chat'] and board['settings']['defaults']['notify_chat']
    board = page('inherit', revision=board['revision'], confirmed=True)
    assert board['teams'][0]['notify_chat'] and board['teams'][0]['overrides'] == {}
    board = configure(defaults)
    assert not board['teams'][0]['notify_chat'] and board['settings']['wide']

    intake = next(a for a in page('agents') if a['name'] == 'Intake')

    selected = request(f'/api/v1/agents/{intake["id"]}', 'GET')
    assert 'agent_team_list_teams' in str(selected), selected

    def invoke(name, **params):
        data = request(
            f'/api/v1/agents/{intake["id"]}/debug',
            json={'text': 'Board task', 'data': {'board_tool': name, 'params': params}},
        )
        payload = json.loads(data['final_text'])
        assert payload.get('ok'), payload
        return payload

    team = board['teams'][0]
    board = page(
        'team',
        revision=board['revision'],
        id=team['id'],
        name='Editorial',
        members=roster_members,
        description='Reports',
        instructions='Use sources',
        leader=leader['id'],
        overrides={'notify_chat': True},
    )
    assert invoke('list_teams')['teams'][0]['team'] == team['id']

    # The native account schedule runs the selected Agent. The plugin owns
    # no timer. Its internal planning, work and final review run separately.
    native = request(
        '/api/v1/operations/schedule.create',
        json={
            'schedule_data': {
                'name': 'Native weekly feedback',
                'schedule_type': 'once',
                'timezone': 'UTC',
                'run_at': (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=5)).isoformat(),
                'action_spec': {'type': 'agent', 'agent_uuid': leader['id'], 'prompt_template': 'NATIVE_TEAM_REQUEST'},
            }
        },
    )
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        board = page('board')
        runs = request('/api/v1/schedules/' + native['uuid'] + '/runs', 'GET')['runs']
        if runs and runs[0]['status'] != 'running':
            assert runs[0]['status'] == 'completed' and (runs[0]['result_summary'] or '').startswith('DISPATCHED '), (
                runs[0]
            )
            if board['cards'][0]['state'] in ('done', 'failed'):
                break
        time.sleep(1)
    scheduled = [c for c in board['cards'] if c['title'] == 'Weekly feedback']
    assert len(scheduled) == 1 and scheduled[0]['state'] == 'done', scheduled
    assert scheduled[0]['flow']['summary'] == 'CHECKED_FEEDBACK' and scheduled[0]['call_count'] == 3
    assert not invoke('list_tasks')['tasks']

    def chat(name, **params):
        reply = request(
            f'/api/v1/agents/{intake["id"]}/debug',
            json={'text': 'TEST_BOT_MESSAGE', 'data': {'board_tool': name, 'params': params}},
        )
        value = json.loads(reply['final_text'])
        assert value['ok'], value
        return value

    # A WebUI debug invocation has no address. Only the platform path has an eligible return target.
    incoming = {'title': 'From a group', 'brief': 'Internal', 'request_id': 'local-1'}
    item = chat('create_task', **incoming)
    assert item['team'] == team['id']
    chat('supplement_task', task=item['task'], request_id='extra', text='Include a short summary.')
    for _ in range(2):
        dispatched = chat('dispatch_task', task=item['task'], target=members[0]['id'], target_id='not-the-chat')
        assert dispatched['task'] == item['task']
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        observed = page('board')['cards'][0]
        if observed.get('notification') == 'sent':
            break
        time.sleep(1)
    assert observed.get('notification') == 'sent' and '_route' not in observed, observed

    def drain_outbox():
        reply = request(f'/api/v1/agents/{intake["id"]}/debug', json={'text': 'TEST_OUTBOX'})
        return json.loads(reply['final_text'])

    page('sync')
    messages = drain_outbox()
    assert len(messages) == 1 and messages[0][:2] == ['group', 'original-chat'], messages
    assert item['task'] in messages[0][-1] and 'Internal' not in messages[0][-1]

    assert observed['state'] == 'done' and len(observed['attempts']) == 1
    # Redelivery after completion must not create another card or send the result again.
    assert chat('create_task', **incoming)['task'] == item['task']
    replayed = page('sync')['cards'][0]
    assert replayed['id'] == observed['id'] and replayed['attempts'] == observed['attempts']
    assert not drain_outbox()
    assert not chat('list_tasks', needs_me=True)['tasks']
    board = page('board')
    sample = {'team': team['id'], 'title': 'Tool dispatch', 'brief': 'Write from chat', 'request_id': 'chat-test'}
    created = invoke('create_task', **sample)
    num = created['task']
    assert invoke('create_task', **sample)['task'] == num
    assert invoke('comment_task', task=num, text='@Writer notes', request_id='note')['state'] == 'todo'
    assert invoke('dispatch_task', task=num, target=members[0]['id'])['state'] == 'running'
    assert invoke('dispatch_task', task=num, target=members[0]['id'])['task'] == num
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        board = page('board')
        if board['cards'][0]['state'] == 'done':
            break
        time.sleep(1)
    assert len(board['cards'][0]['attempts']) == 1
    detail = invoke('get_task', task=num)
    assert detail['state'] == 'done' and detail['output'] == 'OPERATIONS_OK', detail
    # The parent and its linked child have independent task statuses.
    parent_id = board['cards'][0]['id']
    board = page('status', id=parent_id, revision=board['revision'], state='in_progress')
    assert board['cards'][0]['state'] == 'in_progress'
    child = invoke('create_subtask', parent=num, title='Child', brief='Revise it', request_id='child')
    assert child['parent'] == num
    board = page('status', id=parent_id, revision=page('board')['revision'], state='done')
    assert board['cards'][0]['state'] == 'todo'
    assert board['cards'][1]['id'] == parent_id and board['cards'][1]['state'] == 'done'
    assert len(board['cards'][1]['attempts']) == 1
    assert len(invoke('list_tasks')['tasks']) == 2
    assert 'notification' not in detail
    board = page('board')
    board = page('card', revision=board['revision'], team=board['teams'][0]['id'], title='Intro', brief='Write a draft')
    key = board['cards'][0]['id']
    for index, member in enumerate(members):
        if index:
            prior = board['cards'][0]
            board = page('status', id=key, revision=board['revision'], state='todo')
            assert board['cards'][0]['state'] == 'todo'
            assert board['cards'][0]['attempts'] == prior['attempts']
            assert board['cards'][0]['call_count'] == prior['call_count']
        board = page('dispatch', revision=board['revision'], id=key, agent=member['id'], include_previous=index > 0)
        assert board['cards'][0]['state'] == 'running'
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            board = page('sync')
            assert not board['unavailable']
            card = board['cards'][0]
            if card['state'] != 'running':
                break
            time.sleep(1)
        assert card['state'] == 'done', card
        attempt = card['attempts'][-1]
        assert attempt['output'] == 'OPERATIONS_OK'
        assert attempt['agent_run'] and 'schedule' not in attempt
        trace = page('trace', ref=attempt['ref'])
        assert trace['id'] == attempt['agent_run']
        assert trace['status'] == 'completed' and not trace['items']
        with closing(sqlite3.connect(ledger, uri=True)) as db:
            row = db.execute(
                'SELECT agent_id, status, dispatch_attempts FROM agent_run WHERE run_id=?', (attempt['agent_run'],)
            ).fetchone()
            assert row == (member['id'], 'completed', 1)
    assert len({a['agent_run'] for a in card['attempts']}) == 2
    assert page('board')['cards'][0]['state'] == 'done'

    # The browser can close immediately after submission. GET only reads storage.
    board = page('board')
    leader = next(a for a in page('agents') if a['name'] == 'Leader')
    team = board['teams'][0]
    board = page(
        'team',
        revision=board['revision'],
        id=team['id'],
        name=team['name'],
        leader=leader['id'],
        instructions='Use sources',
        description='Reports',
        overrides={'wake_comments': True},
        members=members + [{'id': leader['id'], 'role': 'Coordinator'}],
    )

    def prompt_for(agent_id):
        return request(f'/api/v1/agents/{agent_id}/debug', json={'text': 'GET_CONTEXT'})['final_text']

    assert 'Editorial' not in prompt_for(intake['id'])
    leader_prompt = prompt_for(leader['id'])
    bot_prompt = request(
        f'/api/v1/agents/{leader["id"]}/debug', json={'text': 'TEST_BOT_MESSAGE', 'data': {'check_role': True}}
    )['final_text']
    assert 'Coordinator' in bot_prompt and 'Editorial' in bot_prompt and 'Writer' in bot_prompt, bot_prompt
    assert 'Editorial' in leader_prompt and 'leader' in leader_prompt and 'Coordinator' in leader_prompt, leader_prompt
    assert 'member' in prompt_for(members[0]['id'])
    board = page(
        'card', revision=board['revision'], team=team['id'], title='Cooperate', brief='Publish an announcement'
    )
    parent = board['cards'][0]
    page('coordinate', id=parent['id'], revision=board['revision'], confirmed=True)
    deadline = time.monotonic() + 115
    while time.monotonic() < deadline:
        board = page('board')
        parent = board['cards'][0]
        if parent['state'] != 'running' and not parent.get('pending_notes'):
            break
        time.sleep(2)
    assert parent['state'] == 'done', parent
    flow = parent['flow']
    assert flow['summary'] == 'APPROVAL_PENDING'
    assert [len(s['attempts']) for s in flow['steps']] == [1, 2]
    assert len(flow['reviews']) == 3 and flow['reviews'][0]['checkpoint']
    assert flow['steps'][1]['attempts'][-1]['output'] == 'REVISED'
    work = flow['steps'][0]['attempts'][0]
    trace = page('trace', ref=work['ref'])
    assert trace['id'] == work['agent_run'] and not trace['active']
    # The private ledger records both calls. Only the receipt reaches the Page.
    assert trace['items'] == [] and 'Member finished' not in str(trace)
    with closing(sqlite3.connect(ledger, uri=True)) as db:
        events = db.execute(
            'SELECT data_json FROM agent_run_event WHERE run_id=? AND type=?',
            (work['agent_run'], 'tool.call.completed'),
        )
        assert [json.loads(row[0])['tool_name'] for row in events] == ['agent_team_comment_task'] * 2
    assert len(parent.get('comments', [])) == 1 and parent['comments'][0]['source'] == 'member', parent
    assert parent['attempts'][-1]['output'] == 'LEADER_REPLIED', parent
    page('comment', id=parent['id'], revision=board['revision'], text='Board update')
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        board = page('board')
        parent = board['cards'][0]
        if parent['state'] == 'done' and len(parent['attempts']) == 2:
            break
        time.sleep(1)
    assert len(parent['attempts']) == 2 and parent['attempts'][-1]['output'] == 'BOARD_REPLIED', parent
    assert parent['state'] == 'done'
    tasks = request('/api/v1/schedules?include_archived=true', 'GET')['schedules']
    assert [task['uuid'] for task in tasks] == [native['uuid']]

    # The scheduler must use the saved flow in production mode, including the pinned message start.
    workflows = page('workflows')
    chosen = next(w for w in workflows if w['id'] == created_flow['workflow']['uuid'])
    board = page('board')
    brief = 'Check a new draft'
    board = page(
        'card',
        revision=board['revision'],
        title='welcome',
        brief=brief,
        workflow_id=chosen['id'],
        workflow_version=chosen['updated_at'],
    )
    assert not board['cards'][0]['team']
    page('coordinate', revision=board['revision'], id=board['cards'][0]['id'], confirmed=True)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        board = page('board')
        card = board['cards'][0]
        if card['state'] != 'running':
            break
        time.sleep(1)
    assert card['state'] == 'done' and len(card['attempts']) == 1, card
    a = card['attempts'][0]
    assert a['output'] == 'APPROVED_FROM_SCHEDULE', a
    assert request('/api/v1/schedules/' + a['schedule'], 'GET')['status'] == 'archived'
    assert [step['name'] for step in a['nodes']] == ['Start', 'draft', 'edit', 'Result'], a
    record = request(
        '/api/v1/operations/workflow.execution.get',
        json={'workflow_uuid': chosen['id'], 'execution_uuid': a['execution']},
    )['execution']
    assert record['trigger'] == 'schedule' and record['input_text'] == 'welcome\n\n' + brief
    # Include delayed notifications while the other (non-chat) tasks were running.
    assert not drain_outbox()
    for status in ('in_progress', 'todo', 'done'):
        board = page('status', id=card['id'], revision=board['revision'], state=status)
        assert board['cards'][0]['state'] == status
        assert board['cards'][0]['attempts'] == [a]

    # Only touch Agents created in this disposable instance. The team is not a
    # bot binding. Removing its Agents must not delete or reroute existing work.
    board = page('board')
    prior = board['teams'][0]
    changed = page('collaboration', revision=board['revision'], id=prior['id'], collaboration='direct')
    assert changed['teams'][0] == {**prior, 'collaboration': 'direct'}
    assert changed['cards'] == board['cards']
    for missing in (roster['Writer'], leader['id']):
        response = instance.request(
            'board', 'POST', '/api/v1/operations/agent.delete', record=False, json={'agent_uuid': missing}
        )
        assert response.status_code == 200, response.text
        assert missing not in {row['id'] for row in page('agents')}
        assert page('board') == changed
    repaired = page(
        'team',
        revision=changed['revision'],
        id=prior['id'],
        name=prior['name'],
        leader=roster['Editor'],
        members=[{'id': roster['Editor'], 'role': 'Lead'}, {'id': intake['id'], 'role': 'Intake'}],
    )
    assert repaired['teams'][0]['leader'] == roster['Editor']
    assert repaired['cards'] == board['cards']
