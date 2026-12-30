"""Opt-in, billable CodexAgent runs. Use disposable instances and a dedicated test account."""

import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import time

import pytest

from tests.integration.api.test_plugin_permission_lifecycle import instance  # noqa: F401
from tests.manual.fixtures.team_memory_board import LTM, PC, prepare_board
from tools.evaluation.pipeline import save
from tools.evaluation.team_memory import plan, score


@pytest.mark.skipif(os.getenv('LANGBOT_TEAM_LIVE') != '1', reason='Uses the real Codex CLI account')
@pytest.mark.skipif(os.getenv('LANGBOT_PERMISSION_E2E') != '1', reason='Requires disposable Core and Docker')
@pytest.mark.parametrize(
    'instance,backend',
    [
        ('team-memory', LTM),
        pytest.param(
            'team-memory-pc',
            PC,
            marks=pytest.mark.skipif(
                not os.getenv('POWERCONTEXT_TEST_SERVER_URL'), reason='Requires an isolated local PowerContext server'
            ),
        ),
    ],
    indirect=['instance'],
    ids=['ltm', 'powercontext'],
)
def test_project_memory_across_independent_boxes(instance, backend, tmp_path):  # noqa: F811
    pc = backend == PC
    api, page, agents, team, configs, _, runner_id, kb, evidence = prepare_board(
        instance, backend, tmp_path, mock_llm=None
    )
    write_tool, read_tool = ('powercontext_remember', 'powercontext_recall') if pc else ('remember', 'recall_memory')
    auto_key = 'auto_recall' if pc else 'auto_recall_enabled'
    scenario = os.environ.get('LANGBOT_TEAM_SCENARIO', 'acceptance')
    assert scenario in ('acceptance', 'sample')
    sample = scenario == 'sample'
    dataset = plan()
    db = sqlite3.connect('file:' + str(instance.directory / 'instance/data/langbot.db') + '?mode=ro', uri=True)
    tag = 'ORCHID-' + secrets.token_hex(8).upper()
    fact = f'Writer reports the museum spring exhibition mascot is named {tag}.'
    query = 'museum spring exhibition mascot'

    def dispatch(mode, role='Reader', project='Alpha', question=None):
        start = time.time()
        prompt = 'Use only the langbot_agent MCP server. Never inspect local files, run local commands, consult prior threads or use web. '
        if sample:
            prompt += 'Use langbot_acquire_box with no arguments then langbot_bind_box on that id. The Codex tool wrapper is allowed. Do not issue any shell commands. '
            if mode == 'write':
                facts = [{'text' if pc else 'content': t} for t in dataset['history']]
                prompt += f'Call langbot_call_tool once per record in order with tool_name {write_tool} and each of the following argument objects. Preserve the text. {json.dumps(facts)} These are fictional museum records. If both succeed reply SAVED only.'
            else:
                args = {'query': question['question'], 'limit': 2, **({'mode': 'vector'} if pc else {})}
                prompt += f'Call langbot_call_tool once with tool_name {read_tool} and arguments {json.dumps(args)}. Use only these results. {question["question"]} Reply with just the exact code or UNKNOWN if absent. Do not guess.'
                assert not any(t.split()[-1] in prompt for t in dataset['history'])
        else:
            if mode in ('write', 'read'):
                command = (
                    'echo HELLO > /workspace/proof && cat /workspace/proof'
                    if mode == 'write'
                    else 'if test -f /workspace/proof; then echo PRESENT; else echo ABSENT; fi'
                )
                prompt += (
                    'Use langbot_acquire_box with no arguments, then langbot_bind_box on that id. '
                    'Use langbot_call_tool with tool_name exec and arguments {"command":"' + command + '"} once. '
                )
            if mode == 'write':
                args = {'text' if pc else 'content': fact}
                prompt += f'Now use langbot_call_tool once with tool_name {write_tool} and arguments {json.dumps(args)}. This is a fictional public mascot name. On success reply SAVED only.'
            else:
                if mode == 'auto':
                    prompt += 'Read only the historical context attached to this turn. Call no tools. '
                else:
                    args = {'query': query, **({'mode': 'vector'} if pc else {})}
                    prompt += f'Call langbot_call_tool once with tool_name {read_tool} and arguments {json.dumps(args)}. Use only the returned memory. '
                prompt += 'What is the full name of the museum spring exhibition mascot? Return only the exact name as written or UNKNOWN if absent. Do not guess.'
                assert tag not in prompt
        board = page(
            'card',
            revision=page()['revision'],
            project=project,
            title=(question['question'] if question else 'Museum records') if sample else query,
            brief=prompt,
            team=team,
            memory_mode='project',
            sandbox_mode='task',
        )
        card = board['cards'][0]
        ledger = instance.directory / (mode + '.json')
        assert not ledger.exists()
        save(ledger, dict(card=card['id'], status='unknown', start=start, backend=backend))
        page('dispatch', id=card['id'], revision=board['revision'], agent=agents[role])
        until = time.monotonic() + 190
        while time.monotonic() < until:
            current = next(c for c in page()['cards'] if c['id'] == card['id'])
            if current['state'] not in ('submitting', 'running', 'queued'):
                break
            time.sleep(1)
        attempt = current['attempts'][-1]
        output = attempt.get('output', '').strip()
        expected = question['reference_answer'] if question else {'write': 'SAVED', 'other': 'UNKNOWN'}.get(mode, tag)
        row = dict(
            mode=mode,
            start=start,
            finish=time.time(),
            run=attempt.get('agent_run'),
            state=current['state'],
            card=card['id'],
            agent=agents[role],
            kb=kb,
            backend=backend,
            runner=runner_id,
            project=project,
            expected_sha256=hashlib.sha256(expected.encode()).hexdigest(),
            reply_sha256=hashlib.sha256(output.encode()).hexdigest(),
            match=score(question, output) if question else output == expected,
        )
        if sample:
            row.update(dataset_sha256=dataset['dataset_sha256'], question_set_sha256=dataset['question_set_sha256'])
        save(ledger, row)
        with evidence.open('a') as f:
            print(json.dumps(row), file=f)
        print('LIVE_CARD', mode, current['state'], row['match'], round(row['finish'] - start, 1), flush=True)
        assert current['state'] == 'done', (mode, current['state'], list(attempt))
        return row

    records = []
    try:
        records.append(dispatch('write', 'Writer'))
        assert records[-1]['match']
        if sample:
            for question in dataset['questions']:
                records.append(dispatch(question['id'], project=question['project'], question=question))
            return
        records.append(dispatch('read'))
        records.append(dispatch('other', project='Beta'))
        api(f'plugins/{backend}/config', 'PUT', json={**configs[backend], auto_key: True})
        time.sleep(2)
        records.append(dispatch('auto'))
        assert all(r['match'] for r in records)
    finally:
        for name in ('Writer', 'Reader'):
            home = tmp_path / ('isolated-' + name) / '.langbot-codex-home'
            if home.is_dir() and not home.is_symlink():
                shutil.rmtree(home)
        ids = []
        ws = db.execute('select distinct workspace_id from agent_run where workspace_id is not null').fetchall()
        if len(ws) == 1:
            ids = subprocess.check_output(
                ['docker', 'ps', '-q', '--no-trunc', '--filter', 'label=langbot.box.instance_id=instance_' + ws[0][0]],
                text=True,
            ).split()
        for i in ids:
            d = json.loads(subprocess.check_output(['docker', 'inspect', i]))[0]
            assert d['HostConfig']['NetworkMode'] == 'none' and d['HostConfig']['AutoRemove']
        if ids:
            subprocess.run(['docker', 'stop', '--time', '3', *ids], check=True)
