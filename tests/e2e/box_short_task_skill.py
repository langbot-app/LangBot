"""Opt-in backend comparison through authenticated Skill install and Runner tool calls."""

from __future__ import annotations

import io
import json
import math
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import zipfile

import pytest

from tests.e2e import test_skill_network_runtime as network_tests
from tests.e2e.test_skill_network_runtime import (
    QA_RUNNER_ID,
    _assert_probe,
    _backend_presence,
    _create_agent_bot,
    _data,
    _ensure_qa_plugin,
    _probe,
    _run_record,
    _wait_for_qa_runner,
    _write_skill_runner,
)

publication_gate = network_tests.publication_gate
core_pair = network_tests.core_pair
core_pair_configure = network_tests.core_pair_configure

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.environ.get('LANGBOT_TEST_SHORT_TASK_BACKENDS') != '1', reason='explicit backend comparison'),
]


def test_same_readonly_order_skill_on_docker_and_nsjail(core_pair, core_pair_configure, publication_gate):
    # Both Runtimes support nsjail. The operator chooses Docker by default and
    # then authorizes one immutable Skill to run in a lightweight sandbox.
    assert os.environ.get('LANGBOT_CORE_NETWORK_BACKEND') == 'nsjail'
    a, b = core_pair.a, core_pair.b
    headers = {'Authorization': f'Bearer {core_pair.token}'}
    runner_src = a.root / 'qa-runner-package'
    _write_skill_runner(runner_src)
    runner_zip = Path(shutil.make_archive(str(a.root / 'qa-runner'), 'zip', root_dir=runner_src))
    _ensure_qa_plugin(a.client, core_pair.token, runner_zip)
    assert QA_RUNNER_ID in _wait_for_qa_runner(b.client, core_pair.token)

    name = 'short-order-totals'
    guide = 'Sum the quantity times the unit price of each item in orders.csv.\n'
    package = io.BytesIO()
    with zipfile.ZipFile(package, 'w') as archive:
        archive.writestr(f'{name}/SKILL.md', f'---\nname: {name}\ndescription: Sum order lines\n---\n{guide}')
        archive.writestr(f'{name}/references/guide.md', guide)
        archive.writestr(f'{name}/references/orders.csv', 'qty,price\n2,17\n3,23\n')
        archive.writestr(
            f'{name}/scripts/probe.py',
            'import csv\nfrom pathlib import Path\n'
            'with (Path(__file__).resolve().parents[1] / "references/orders.csv").open() as source:\n'
            '    print(sum(int(row["qty"]) * int(row["price"]) for row in csv.DictReader(source)))\n',
        )
        archive.writestr(
            f'{name}/scripts/main.py',
            'import csv, json, resource, sys\nfrom pathlib import Path\n'
            'with (Path(__file__).resolve().parents[1] / "references/orders.csv").open() as source:\n'
            '    total = sum(int(r["qty"]) * int(r["price"]) for r in csv.DictReader(source))\n'
            'usage = resource.getrusage(resource.RUSAGE_SELF)\n'
            'print(json.dumps({"id": json.loads(sys.argv[1])["id"], "total": total, '
            '"process_cpu_ms": (usage.ru_utime+usage.ru_stime)*1000, "peak_rss_kib": usage.ru_maxrss}))\n',
        )
    installed = _data(
        a.client.post(
            '/api/v1/skills/install/upload',
            headers=headers,
            files={'file': ('order.zip', package.getvalue(), 'application/zip')},
        )
    )['skills'][0]
    revision = installed['revision']
    url = f'/api/v1/skills/{name}/run-stateless'
    settings = '/api/v1/workspaces/current/sandbox'
    base_policy = {'backend': 'docker', 'limits': {'cpus': 0.25, 'memory_mb': 128, 'pids_limit': 32}}
    _data(a.client.put(settings, headers=headers, json=base_policy))
    body = {'inputs': {'id': 'warmup'}}
    assert b.client.post(url, headers=headers, json=body).status_code == 403
    assert b.client.post(url, headers=headers, json={**body, 'session_id': 'bound'}).status_code == 400
    assert b.client.post(url, headers=headers, json={**body, 'backend': 'nsjail'}).status_code == 400

    # An already-bound Agent run is waiting with the old selection when the
    # operator enables routing. It must continue running on its original Box.
    agent, bot = _create_agent_bot(a, headers, ['activate', 'read_skill_resource', 'exec'], backend='docker')
    gate, arrived, release = publication_gate
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(_probe, a, bot, name=name, gate=gate)
        try:
            assert arrived['pinned'].wait(60)
            policy = {**base_policy, 'nsjail_skill_revisions': {name: revision}}
            enabled = _data(a.client.put(settings, headers=headers, json=policy))
            assert enabled['effective_backend'] == 'docker'
            assert enabled['nsjail_skill_revisions'] == {name: revision}
        finally:
            for event in release.values():
                event.set()
        report = pending.result(timeout=60)
    _assert_probe(report, revision, '103', guide)
    assert _run_record(a, headers, agent, report['run_id'])['metadata']['activated_skills'][name] == revision
    sessions = _data(a.client.get('/api/v1/box/sessions', headers=headers))
    assert len(sessions) == 1 and sessions[0]['backend_name'] == 'docker', sessions
    core_pair_configure.sessions.append((sessions[0], {}))
    _backend_presence(sessions[0], True, {})

    workspace_id = _data(b.client.get('/api/v1/workspaces/current', headers=headers))['workspace']['uuid']
    for scope in ('runtime.operate', 'resource.view'):
        key = _data(
            b.client.post('/api/v1/apikeys', headers=headers, json={'name': 'limited task', 'scopes': [scope]})
        )['key']['key']
        response = b.client.post(url, headers={'X-API-Key': key, 'X-Workspace-Id': workspace_id}, json=body)
        assert response.status_code == 403, response.text
    pairs = int(os.environ.get('LANGBOT_SHORT_TASK_PAIRS', '20'))
    assert pairs >= 4
    sentinel = 'short-task-private-order-'
    rows = []
    warmup = []
    for i in range(-1, pairs):
        # A caller can opt out of acceleration, but cannot opt into any backend
        # that the Workspace owner has not approved. Both arms use the same URL.
        for use_default in (True, False) if i % 2 == 0 else (False, True):
            body = {'inputs': {'id': f'{sentinel}{i}'}, 'workspace_default': use_default}
            then = time.perf_counter()
            data = _data(b.client.post(url, headers=headers, json=body))
            elapsed = (time.perf_counter() - then) * 1000
            observed = json.loads(data['output'])
            assert (observed['id'], observed['total']) == (f'{sentinel}{i}', 103), data
            expected = 'docker' if use_default else 'nsjail'
            assert (data['backend'], data['revision']) == (expected, revision), data
            target = rows if i >= 0 else warmup
            target.append(
                {
                    'pair': i,
                    'backend': data['backend'],
                    'http_ms': elapsed,
                    'exec_ms': data['execution_ms'],
                    'process_cpu_ms': observed['process_cpu_ms'],
                    'peak_rss_kib': observed['peak_rss_kib'],
                }
            )
    assert not _data(b.client.get('/api/v1/box/sessions', headers=headers))
    assert _data(b.client.get('/api/v1/box/status', headers=headers))['capacity']['used'] == 0
    summary = {}
    for backend in ('docker', 'nsjail'):
        samples = [r for r in rows if r['backend'] == backend]
        summary[backend] = {}
        for key in ('http_ms', 'exec_ms', 'process_cpu_ms', 'peak_rss_kib'):
            values = sorted(r[key] for r in samples)
            summary[backend][key] = {'p50': statistics.median(values), 'p95': values[math.ceil(len(values) * 0.95) - 1]}
    if report_path := os.environ.get('LANGBOT_SHORT_TASK_REPORT'):
        Path(report_path).write_text(
            json.dumps({'pairs': pairs, 'warmup': warmup, 'summary': summary, 'rows': rows}, indent=2)
        )

    # A slower P95 coupled with consistent median losses across both halves
    # is an actionable same-build policy regression on the dedicated job.
    delta = [
        b['http_ms'] - a['http_ms']
        for i in range(pairs)
        for a, b in [sorted(rows[i * 2 : i * 2 + 2], key=lambda row: row['backend'])]
    ]
    assert not (
        summary['nsjail']['http_ms']['p95'] > summary['docker']['http_ms']['p95']
        and min(statistics.median(delta[: pairs // 2]), statistics.median(delta[pairs // 2 :])) > 0
    ), summary
    log_dir = b.root.parent / (b.root.name + '-runtimes') / 'box'
    backend_logs = list(log_dir.glob('*.log'))
    assert backend_logs and all(sentinel not in log.read_text(errors='replace') for log in backend_logs)
    assert b.client.post(url, headers=headers, json={**body, 'name': 'another-skill'}).status_code == 400
    too_large = b.client.post(url, headers=headers, json={'inputs': {'id': 'a' * 32768}})
    assert too_large.status_code == 400 and '32 KiB' in too_large.text

    for backend, digest, reason in [
        ('nsjail', revision, 'self-hosted Docker'),
        ('docker', 'mutable-tag', 'immutable revision digest'),
        ('docker', 'sha256:' + 'f' * 64, 'currently installed'),
    ]:
        invalid = a.client.put(
            settings, headers=headers, json={'backend': backend, 'nsjail_skill_revisions': {name: digest}}
        )
        assert invalid.status_code == 400 and reason in invalid.text, invalid.text
    saved = _data(b.client.get(settings, headers=headers))
    assert saved['effective_backend'] == 'docker' and saved['nsjail_skill_revisions'] == {name: revision}

    # The actual entry raises KeyError without the order ID. A failed process
    # must end the request and release the one-shot session.
    failed = b.client.post(url, headers=headers, json={'inputs': {}})
    assert failed.status_code == 500 and failed.json()['code'] == 'application_error', failed.text
    assert not _data(b.client.get('/api/v1/box/sessions', headers=headers))
    assert _data(b.client.get('/api/v1/box/status', headers=headers))['capacity']['used'] == 0
    assert _data(a.client.delete(settings, headers=headers)) == {'reset': True}
    assert _data(b.client.get(settings, headers=headers))['nsjail_skill_revisions'] == {}
    assert b.client.post(url, headers=headers, json=body).status_code == 403
    _data(a.client.put(settings, headers=headers, json=policy))
    changed = io.BytesIO()
    with zipfile.ZipFile(package) as original, zipfile.ZipFile(changed, 'w') as archive:
        for entry in original.namelist():
            data = original.read(entry)
            archive.writestr(entry, data + b'\n# updated\n' if entry.endswith('/main.py') else data)
    _data(
        a.client.post(
            f'/api/v1/skills/{name}/package',
            headers=headers,
            data={'base_revision': revision},
            files={'file': ('updated.zip', changed.getvalue(), 'application/zip')},
        )
    )
    for use_default in (False, True):
        refused = b.client.post(url, headers=headers, json={'inputs': {}, 'workspace_default': use_default})
        assert refused.status_code == 400 and 'approved' in refused.text, refused.text
    assert not _data(b.client.get('/api/v1/box/sessions', headers=headers))
    # Revoking the grant also blocks callers requesting the default backend.
    _data(a.client.put(settings, headers=headers, json={**base_policy, 'nsjail_skill_revisions': {}}))
    assert b.client.post(url, headers=headers, json={'inputs': {}, 'workspace_default': True}).status_code == 403
