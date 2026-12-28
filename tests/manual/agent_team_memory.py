"""Requires isolated Core and offline Docker with python:3.12-alpine cached."""

import json
import os
import subprocess
import time

import pytest

from tests.integration.api.test_plugin_permission_lifecycle import instance  # noqa: F401
from tests.manual.fixtures.team_memory_board import LTM, PC, TEAM, prepare_board


@pytest.fixture
def offline_boxes(instance):  # noqa: F811
    """Scope cleanup to this fresh instance, including a failed assertion before the last dispatch."""
    (lock,) = (instance.directory / 'instance/data/box').glob('instance_*.lock')

    def inspect_owned():
        ids = subprocess.check_output(
            ['docker', 'ps', '-q', '--no-trunc', '--filter', 'label=langbot.box.instance_id=' + lock.stem],
            text=True,
        ).split()
        boxes = {}
        for container in ids:
            info = json.loads(subprocess.check_output(['docker', 'inspect', container]))[0]
            labels = info['Config']['Labels']
            assert labels['langbot.box.instance_id'] == lock.stem and labels['langbot.box'] == 'true'
            assert info['HostConfig']['AutoRemove'] and info['HostConfig']['NetworkMode'] == 'none'
            boxes[container] = labels['langbot.session_id']
        return boxes

    assert not inspect_owned()
    try:
        yield inspect_owned
    finally:
        ids = inspect_owned()
        if ids:
            subprocess.run(['docker', 'stop', '--time', '3', *ids], check=True)
        assert not inspect_owned()


@pytest.mark.skipif(os.getenv('LANGBOT_PERMISSION_E2E') != '1', reason='Requires disposable Core and Docker')
@pytest.mark.parametrize(
    'instance,backend',
    [
        pytest.param(
            'team-memory',
            LTM,
            marks=[pytest.mark.agent_team_journey, pytest.mark.contract('team_project_memory_ltm')],
        ),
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
def test_project_memory_across_independent_boxes(instance, backend, tmp_path, mock_llm, offline_boxes):  # noqa: F811
    pc = backend == PC
    auto_key = 'auto_recall' if pc else 'auto_recall_enabled'
    api, page, agents, team, configs, permissions, _, kb, evidence = prepare_board(
        instance, backend, tmp_path, mock_llm=mock_llm
    )

    def dispatch(title, role='Reader', project='Alpha', memory='project', sandbox='task', on_queued=None, reopen=None):
        start = time.time()
        if reopen:
            board = page('status', revision=page()['revision'], id=reopen, state='todo')
        else:
            board = page(
                'card',
                revision=page()['revision'],
                project=project,
                title=title + ' checkpoint',
                brief='Checkpoint',
                team=team,
                memory_mode=memory,
                sandbox_mode=sandbox,
            )
        card = board['cards'][0]
        assert not reopen or card['id'] == reopen
        submitted = page('dispatch', id=card['id'], revision=board['revision'], agent=agents[role])
        if on_queued:
            (queued,) = submitted['cards'][0]['attempts']
            assert queued['status'] == 'queued'
            on_queued(queued['schedule'])
        until = time.monotonic() + 70
        while time.monotonic() < until:
            current = page()['cards'][0]
            if current['state'] not in ('submitting', 'running', 'queued'):
                break
            time.sleep(0.6)
        assert current['id'] == card['id'] and len(current['attempts']) == len(card['attempts']) + 1
        attempt = current['attempts'][-1]
        assert current['state'] == 'done', attempt
        record = json.loads(attempt['output'])
        record.update(start=start, finish=time.time(), backend=backend, sandbox=sandbox)
        record.update(
            card=card['id'], actor=agents[role], schedule=attempt['schedule'], project=project, memory=memory, kb=kb
        )
        with evidence.open('a') as f:
            print(json.dumps(record), file=f)
        assert record['mode'] == title and record['run'] == attempt['agent_run']
        assert 'error' not in record and not record['profile'], record
        return record

    # Independent projects prevent another pair's write from satisfying a shared read.
    boxes = set()
    reads = {}
    for project, memory, sandbox in (
        ('Alpha', 'project', 'task'),
        ('Files', 'task', 'project'),
        ('Private', 'task', 'task'),
        ('Together', 'project', 'project'),
    ):
        a = dispatch('write', 'Writer', project, memory, sandbox)
        b = dispatch('read', 'Reader', project, memory, sandbox)
        assert a['conversation'] != b['conversation'] and not b['auto']
        assert boxes.isdisjoint({a['box'], b['box']})
        boxes.update((a['box'], b['box']))
        assert (a['box'] == b['box']) == (sandbox == 'project')
        assert a['file'] != 'ABSENT'
        assert b['file'] == (a['file'] if sandbox == 'project' else 'ABSENT')
        reads[project] = b['hits']
        if memory == 'task':
            assert not b['hits']
            continue
        (hit,) = b['hits']
        assert hit['hash'] == a['written']
        if pc:
            assert hit['artifact'] == a['artifact'] and a['source_accepted']
        else:
            assert hit['source'] == a['run'] and hit['sender'] == 'agent:' + a['actor']

    other = dispatch('read', project='Beta', sandbox='project')
    assert other['box'] not in boxes and other['file'] == 'ABSENT' and not other['hits']
    boxes.add(other['box'])
    api(f'plugins/{backend}/config', 'PUT', json={**configs[backend], auto_key: True})
    time.sleep(2)
    auto = dispatch('auto')
    assert auto['auto'] and auto['copies'] == 1 and auto['hits'] == reads['Alpha']
    assert auto['recalled'] == [reads['Alpha'][0]['hash']]
    # Exercise both directions of a scope switch within the same project.
    for isolated in (
        dispatch('other-auto', project='Beta'),
        dispatch('private', memory='task'),
        dispatch('project-after-private', project='Files'),
    ):
        assert not isolated['hits'] and not isolated['auto'], isolated
    perms = permissions[TEAM]

    def revoke_queued(schedule):
        # Require a real queued assignment with a pinned provider. A revoke before
        # submission or after execution would exercise a different permission boundary.
        api(
            f'plugins/{TEAM}/permissions',
            'PUT',
            json={
                **perms,
                'confirm': True,
                'capabilities': [c for c in perms['capabilities'] if c != 'schedule.plugin_tools'],
            },
        )
        assert api(f'schedules/{schedule}/runs', 'GET')['runs'] == []
        spec = api(f'schedules/{schedule}', 'GET')['action_spec']
        assert spec['requested_tool_sources']['powercontext_recall' if pc else 'recall_memory'] == backend

    queued = dispatch('queued-denied', on_queued=revoke_queued)
    assert queued.get('denial') == 'PermissionDeniedError' and not queued['auto'], queued
    denied = dispatch('denied')
    assert denied.get('denial') == 'PermissionDeniedError' and not denied['auto'], denied
    # A stopped worker or missing memory cannot satisfy the revocation control.
    api(f'plugins/{TEAM}/permissions', 'PUT', json={**perms, 'confirm': True})
    restored = dispatch('restored')
    assert restored['copies'] == 1 and restored['hits'] == reads['Alpha']
    assert restored['recalled'] == auto['recalled']

    # Three independent runs on one card. Both Agents use the same absolute path.
    settings = dict(project='PerMember', memory='task', sandbox='member')
    first = dispatch('files', 'Writer', **settings)
    peer = dispatch('files', 'Reader', reopen=first['card'], **settings)
    again = dispatch('files', 'Writer', reopen=first['card'], **settings)
    assert len({item['run'] for item in (first, peer, again)}) == 3
    assert first['box'] == again['box'] != peer['box']
    assert first['file'] == again['file'] != peer['file']
    assert boxes.isdisjoint({first['box'], peer['box']})
    boxes.update((first['box'], peer['box']))

    labels = offline_boxes().values()
    assert len(labels) == len(boxes) == 9
    assert all(any(label.endswith(box) for label in labels) for box in boxes)
