"""Opt-in backend comparison through authenticated Skill install and Runner tool calls."""

from __future__ import annotations

import io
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

core_pair = network_tests.core_pair
core_pair_configure = network_tests.core_pair_configure

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.environ.get('LANGBOT_TEST_SHORT_TASK_BACKENDS') != '1', reason='explicit backend comparison'),
]


def test_same_readonly_order_skill_on_docker_and_nsjail(core_pair, core_pair_configure):
    # The shared fixture configures the existing delegated nsjail parent on
    # both independent Runtimes. The Workspace selects Docker for the first Run.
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
    installed = _data(
        a.client.post(
            '/api/v1/skills/install/upload',
            headers=headers,
            files={'file': ('order.zip', package.getvalue(), 'application/zip')},
        )
    )['skills'][0]
    for replica, backend in ((a, 'docker'), (b, 'nsjail')):
        selection = {'backend': backend, 'limits': {'cpus': 0.25, 'memory_mb': 128, 'pids_limit': 32}}
        saved = _data(replica.client.put('/api/v1/workspaces/current/sandbox', headers=headers, json=selection))
        assert saved['effective_backend'] == backend
        agent, bot = _create_agent_bot(replica, headers, ['activate', 'read_skill_resource', 'exec'], backend=backend)
        report = _probe(replica, bot, name=name)
        _assert_probe(report, installed['revision'], '103', guide)
        record = _run_record(replica, headers, agent, report['run_id'])
        assert record['metadata']['activated_skills'][name] == installed['revision']
        sessions = _data(replica.client.get('/api/v1/box/sessions', headers=headers))
        assert len(sessions) == 1 and sessions[0]['backend_name'] == backend, sessions
        core_pair_configure.sessions.append((sessions[0], {}))
        _backend_presence(sessions[0], True, {})
