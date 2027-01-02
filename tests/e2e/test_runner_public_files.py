"""One installed SDK-only Runner under chat, direct message, and private task delivery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3

import pytest
import yaml

from tests.e2e.test_codex_video_delivery import _create_runner_bot, _data, _wait, _webhook_payload, feishu  # noqa: F401
from tests.e2e.utils import runner_runtime as runtime

pytestmark = [pytest.mark.e2e, pytest.mark.runner_files]


@pytest.fixture(scope='module')
def runner_e2e_tmpdir(tmp_path_factory):
    # Preserve logs in the isolated pytest base directory for the Daily scanner.
    return tmp_path_factory.mktemp('public-files')


@pytest.fixture(scope='module')
def runner_e2e_config_path(runner_e2e_tmpdir, runner_e2e_port, runner_runtime_ports):
    path = runtime.write_runner_config(runner_e2e_tmpdir, runner_e2e_port, runner_runtime_ports)
    root = runner_e2e_tmpdir / 'agent-runner-qa-package'
    manifest_path = root / 'manifest.yaml'
    manifest = yaml.safe_load(manifest_path.read_text())
    manifest['spec']['components'] = {'Runner': manifest['spec']['components']['Runner']}
    manifest['spec']['permissions'] = {'capabilities': []}
    manifest_path.write_text(yaml.safe_dump(manifest))
    runner = root / 'components/runner/default.yaml'
    definition = yaml.safe_load(runner.read_text())
    definition['spec']['config'] = []
    definition['spec']['capabilities']['multimodal_input'] = True
    runner.write_text(yaml.safe_dump(definition))
    shutil.copyfile(Path(__file__).parent / 'utils/public_file_runner.py', runner.with_suffix('.py'))
    shutil.make_archive(str(runner_e2e_tmpdir / 'agent-runner-qa'), 'zip', root_dir=root)
    return path


def _terminal(directory, *, run_id=None, conversation_id=None):
    def read():
        db = directory / 'data/langbot.db'
        with closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True)) as connection:
            return connection.execute(
                'SELECT run_id, status, status_reason, runner_id, authorization_json FROM agent_run '
                'WHERE (run_id=? OR conversation_id=?) '
                "AND status IN ('completed', 'failed', 'cancelled', 'timeout')",
                (run_id, conversation_id),
            ).fetchall()

    ((run_id, status, reason, runner_id, authorization),) = _wait(read)
    assert runner_id == runtime.QA_RUNNER_ID
    grants = json.loads(authorization)['available_apis']
    assert grants['box'] is False and grants['input_attachments']
    return run_id, status, reason, grants


@pytest.mark.parametrize(
    'target',
    [
        pytest.param('pipeline', marks=pytest.mark.contract('chat_and_cancel')),
        pytest.param('agent', marks=pytest.mark.contract('direct_and_cancel')),
    ],
)
def test_sdk_files_reach_only_their_original_group(
    qa_runner,
    runner_e2e_tmpdir,
    feishu,  # noqa: F811
    target,
    record_testsuite_property,
):
    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}
    assert _data(client.get('/api/v1/box/status', headers=headers))['enabled'] is False
    bot = _create_runner_bot(
        client, headers, {}, feishu, 'lark-omni', target, 'CSV totals', runner_id=runtime.QA_RUNNER_ID
    )
    cases = {
        'a': (b'amount\n17\n12\n5\n', b'count,total\n3,34\n'),
        'b': (b'amount\n212\n', b'count,total\n1,212\n'),
        'cancel': (b'amount\n19\n-10\n', None),
    }
    offset = len(feishu.file_replies)
    sent = len(feishu.sent)
    destinations = {}

    def post(case):
        group, message, key, url = destinations[case]
        feishu.workbooks[url] = cases[case][0]
        event = _webhook_payload(message, group, 'group', 'file', {'file_key': key, 'file_name': 'orders.csv'})
        response = client.post(f'/bots/{bot}', json=event)
        assert response.status_code == 200, response.text

    for case in cases:
        tag = f'csv_{target}_{case}'
        message, key = f'om_{tag}', f'file_v3_{tag}'
        url = f'/open-apis/im/v1/messages/{message}/resources/{key}?type=file'
        destinations[case] = (f'oc_{tag}', message, key, url)
    # Identical source and output names in concurrent conversations must remain isolated.
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(post, ('a', 'b')))
    post('cancel')
    for case, (_, expected) in cases.items():
        group, message, _, url = destinations[case]
        run, status, reason, grants = _terminal(runner_e2e_tmpdir, conversation_id='group_' + group)
        assert grants['run_outputs'] and grants['output_reply'] and not grants['output_commit']
        assert feishu.resource_requests.count(url) == 1
        assert status == ('completed' if expected else 'cancelled'), (run, status, reason)
        if expected:
            (key,) = _wait(lambda: [key for to, key in feishu.file_replies[offset:] if to in (group, message)])
            assert feishu.uploads[key] == ('summary.csv', expected)
        record_testsuite_property(f'{target}-{case}', f'{run} {group} {status}')
    assert len(feishu.file_replies[offset:]) == 2
    assert sum(m.get('msg_type') == 'file' for m in feishu.sent[sent:]) == 2
    # The multi-row report keeps its terminal text exactly once. The other report is file-only.
    assert sum('Summary ready' in m['content'] for m in feishu.sent[sent:]) == 1, feishu.sent[sent:]
    assert ('summary.csv', b'count,total\n2,9\n') not in feishu.uploads.values()


@pytest.mark.parametrize(
    'publication',
    [
        pytest.param(True, marks=pytest.mark.contract('private_publication')),
        pytest.param(False, marks=pytest.mark.contract('publication_denied')),
    ],
)
def test_sdk_files_private_task_publishes_only_to_the_owner(
    qa_runner,
    runner_e2e_tmpdir,
    feishu,  # noqa: F811
    publication,
    record_testsuite_property,
):
    from tests.e2e.test_scheduled_tasks_e2e import INTERVAL, SCHEDULES, _terminal_run

    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}
    before = list(feishu.file_replies)
    agent = {
        'kind': 'agent',
        'name': f'Private CSV totals {publication}',
        'supported_event_patterns': ['message.*'],
        'config': {'runner': {'id': runtime.QA_RUNNER_ID}, 'runner_config': {runtime.QA_RUNNER_ID: {}}},
    }
    agent_id = _data(client.post('/api/v1/agents', headers=headers, json=agent))['uuid']
    if publication:
        policy = f'/api/v1/artifacts/producers/agent/{agent_id}/publication'
        _data(client.put(policy, headers=headers, json={'enabled': True}))
    upload = {'file': ('orders.csv', b'amount\n41\n7\n', 'text/csv')}
    source = _data(client.post('/api/v1/artifacts', headers=headers, files=upload))['id']
    action = {'type': 'agent', 'agent_uuid': agent_id, 'prompt_template': 'Summarize', 'artifact_ids': [source]}
    spec = {**INTERVAL, 'name': agent['name'], 'action_spec': action}
    task = _data(client.post(SCHEDULES, headers=headers, json=spec))['uuid']
    trigger = _data(client.post(f'{SCHEDULES}/{task}/trigger', headers=headers))['uuid']
    result = _terminal_run(client, headers, task, trigger)
    assert result['status'] == ('completed' if publication else 'failed'), result
    assert result['agent_run_id']
    run, status, reason, grants = _terminal(runner_e2e_tmpdir, run_id=result['agent_run_id'])
    assert status == result['status'] and not grants['output_reply']
    assert grants['run_outputs'] is publication and grants['output_commit'] is publication
    assert feishu.file_replies == before
    if not publication:
        assert 'Output permission required' in reason and not result.get('output_artifact_ids'), result
        record_testsuite_property('private-denied', f'{run} {status}')
        return
    (output,) = result['output_artifact_ids']
    url = f'/api/v1/artifacts/{output}/content'
    response = client.get(url, headers=headers)
    assert response.status_code == 200 and response.content == b'count,total\n2,48\n'
    key_spec = {'name': 'other-reader', 'scopes': ['workspace.view', 'resource.view']}
    key = _data(client.post('/api/v1/apikeys', headers=headers, json=key_spec))['key']
    try:
        assert client.get(url, headers={'X-API-Key': key['key']}).status_code == 404
    finally:
        assert client.delete(f'/api/v1/apikeys/{key["id"]}', headers=headers).status_code == 200
    record_testsuite_property('private-report', f'{run} {output} {status}')
