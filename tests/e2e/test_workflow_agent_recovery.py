"""Exercise the saved file delegation policy across independent Core processes."""

from contextlib import contextmanager
from functools import partial
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import time
from uuid import uuid4
from xml.etree import ElementTree as ET
import zipfile

import httpx
import pytest
import yaml

from tests.e2e.test_agent_file_journey import _orders
from tests.e2e.test_codex_video_delivery import _data, _webhook_payload, feishu  # noqa: F401
from tests.e2e.test_runtime_file_delivery import connected_node
from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories
from tests.e2e.utils.journey_storage import journey_storage  # noqa: F401
from tests.e2e.utils.process_manager import LangBotProcess, find_project_root

pytestmark = [pytest.mark.e2e, pytest.mark.skipif(not os.getenv('LANGBOT_TEST_LBCTL'), reason='requires paired lbctl')]

UTILS = Path(__file__).parent / 'utils'
WORKFLOWS = '/api/v1/workflows'


class _InterruptedCore(LangBotProcess):
    def _plain_command(self):
        return [sys.executable, str(UTILS / 'workflow_recovery_crash.py'), *self.cli_args]


def _configure(root, port, storage):
    path = create_minimal_config(root, port=port)
    create_test_directories(root)
    config = yaml.safe_load(path.read_text())
    storage.configure(config)
    config['api']['host'] = '127.0.0.1'
    config['system']['jwt']['secret'] = uuid4().hex
    config['plugin'].update(enable=False, enable_marketplace=False)
    config['box']['enabled'] = False
    path.chmod(0o600)
    path.write_text(yaml.safe_dump(config))


@contextmanager
def _core(root, port, scenario, *, interrupt=False):
    kind = _InterruptedCore if interrupt else LangBotProcess
    server = kind(
        find_project_root(),
        root,
        port=port,
        timeout=90,
        collect_coverage=False,
        cli_args=[scenario] if interrupt else [],
    )
    try:
        assert server.start()
        with httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False, timeout=35) as client:
            yield server.process, client
    finally:
        server.stop(timeout=15)
        logs = Path(os.getenv('LANGBOT_WORKFLOW_RECOVERY_LOGS') or root / 'logs')
        logs.mkdir(parents=True, exist_ok=True)
        for source in root.glob('langbot.*.log'):
            shutil.move(source, logs / f'{scenario}-{"initial" if interrupt else "restarted"}-{source.name}')


def _node(name, kind, **config):
    return {'id': name, 'name': name, 'type': kind, 'config': config}


def _graph(bot, agent, group):
    nodes = [
        _node('start', 'start', type='message'),
        _node(
            'submit',
            'dispatch_agent',
            target_uuid=agent,
            bot_uuid=bot,
            allowed_chats='group:' + group,
            allowed_senders='ou_user',
            text='Calculate paid orders under commission-v3 paid=5%',
            input_files='订单.xlsx',
            ttl_seconds=180,
        ),
        _node('independent', 'remember', scope='workflow', items=[{'key': 'passes', 'op': 'increment', 'value': '1'}]),
        _node('collect', 'agent_receipt', dispatch_id='submit', action='wait', reply_files='commission.xlsx'),
    ]
    return {'nodes': nodes, 'edges': [{'from': a['id'], 'to': b['id']} for a, b in zip(nodes, nodes[1:])]}


def _provision(client, headers, runner, peer, group):
    def post(route, **body):
        return _data(client.post(route, headers=headers, json=body))

    child = post(
        '/api/v1/agents',
        name='Settlement',
        kind='agent',
        config={
            'runner': {'id': runner},
            'runner_config': {runner: {'timeout': 60}},
            'allowed_platform_tools': [],
            'allowed_tools': [],
        },
    )['uuid']
    _data(client.put(f'/api/v1/artifacts/producers/agent/{child}/publication', headers=headers, json={'enabled': True}))
    bot = post(
        '/api/v1/platform/bots',
        name='Orders',
        adapter='lark-omni',
        enable=False,
        event_bindings=[],
        adapter_config={
            'app_id': 'cli_recovery',
            'app_secret': 'qa',
            'bot_name': 'qa',
            'domain': 'custom',
            'custom_domain': peer.url,
            'enable-webhook': True,
            'verification-token': 'verify',
            'encrypt-key': '',
            'enable-stream-reply': False,
            'app_type': 'self',
        },
        message_policy={'trigger': {'group-respond-rules': {'enabled': False}}},
    )['uuid']
    saved = post(WORKFLOWS, name='Order commission', graph=_graph(bot, child, group))
    assert not saved['issues'], saved['issues']
    assert 'delegation_approval' not in saved['workflow']
    workflow = saved['workflow']['uuid']
    route = {
        'id': 'commission',
        'event_pattern': 'message.received',
        'target_type': 'workflow',
        'target_uuid': workflow,
    }
    _data(client.put(f'/api/v1/platform/bots/{bot}', headers=headers, json={'enable': True, 'event_bindings': [route]}))
    return bot, workflow, child


def _live_rows(rows, columns):
    return rows(f"SELECT {columns} FROM workflow_executions WHERE trigger='message'")


def _executions(rows):
    return _live_rows(rows, 'uuid,status,error')


def _routes(rows):
    for (raw_event,) in rows("SELECT metadata_json FROM event_log WHERE source='platform'"):
        yield from json.loads(raw_event or '{}').get('routes', [])


def _runs(rows):
    return rows('SELECT run_id,agent_id,status FROM agent_run')


def _progress(rows):
    return [json.loads(value) for (value,) in rows("SELECT value FROM workflow_memory WHERE key='passes'")]


def _published_pair(rows, storage, run_id, source_id, source_digest, result_digest):
    """Only the published child output is pinned for the original input's owner."""
    [(original, result, owner_run, original_sha, result_sha, source_ref, result_ref)] = rows(
        """
        SELECT i.id, o.id, o.owner_id, i.digest, o.digest, i.content_ref, o.content_ref
        FROM artifacts i
        JOIN artifacts o ON o.workspace_uuid = i.workspace_uuid
                        AND o.manager_type = i.owner_type AND o.manager_id = i.owner_id
        JOIN artifact_references r ON r.workspace_uuid = o.workspace_uuid AND r.artifact_id = o.id
        WHERE i.name = '订单.xlsx' AND i.owner_type = 'account' AND i.deleted_at IS NULL
          AND o.owner_type = 'run_output' AND o.name = 'commission.xlsx' AND o.deleted_at IS NULL
          AND r.holder_type = 'principal'
        """
    )
    assert (owner_run, original) == (run_id, source_id)
    assert (original_sha, result_sha) == (source_digest, result_digest)
    assert rows("SELECT artifact_id FROM artifact_references WHERE holder_type='principal'") == [(result,)]
    objects = storage.verify_objects(run_id, source_digest, result_digest)
    if storage.backend == 'postgres-minio':
        assert objects['source']['artifact_id'] == source_id
        assert objects['published']['artifact_id'] == result
    else:
        # Check the same physical payloads in database-backed SQLite, independently
        # of the bytes and digest returned by the execution machine.
        contents = rows("""
            SELECT c.ref, c.value FROM content_objects c
            JOIN artifacts a ON a.workspace_uuid=c.workspace_uuid AND a.content_ref=c.ref
            WHERE c.owner_type='artifact' AND c.owner=a.id AND c.backend='database'
              AND a.name IN ('订单.xlsx','commission.xlsx') AND a.deleted_at IS NULL
        """)
        assert {ref: hashlib.sha256(data).hexdigest() for ref, data in contents} == {
            source_ref: source_digest,
            result_ref: result_digest,
        }
    return (result, source_ref, result_ref), objects


def _preview(client, headers, workflow, rows):
    # Manual test runs must not acquire an approval from the persisted graph,
    # even when the caller disables simulation for other step types.
    for simulate in (True, False):
        response = _data(
            client.post(
                f'{WORKFLOWS}/{workflow}/test',
                headers=headers,
                json={'text': 'Preview order', 'session_type': 'group', 'simulate': simulate},
            )
        )
        assert response['status'] == 'completed', response['error']
        assert not response['replies']
        _, submit, _, receipt = response['steps']
        for step in (submit, receipt):
            result = step['outputs']
            assert result['status'] == 'simulated' and not result['request_id'] and not result['run_id']
        assert receipt['outputs']['delivery'] == 'none' and not receipt['outputs']['output_artifact_ids']
    assert _runs(rows) == [] and _progress(rows) == []


def _until(predicate, process=None, *, seconds=75):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        if process is not None:
            assert process.poll() is None, f'Core exited early ({process.returncode})'
        time.sleep(0.1)
    pytest.fail('Timed out waiting for ' + predicate.__name__)


@pytest.mark.parametrize('boundary', ['accepted', 'before', 'after', 'revoked'])
def test_workflow_restart_reconciles_the_original_receipt(
    tmp_path,
    unused_tcp_port_factory,
    feishu,  # noqa: F811
    journey_storage,  # noqa: F811
    boundary,
    record_testsuite_property,
    monkeypatch,
):
    monkeypatch.delenv('LANGBOT_REGRESSION_DATABASE_URL', raising=False)
    port = unused_tcp_port_factory()
    _configure(tmp_path, port, journey_storage)
    rows = partial(journey_storage.rows, tmp_path)
    group, message = f'oc_recover_{boundary}', f'om_recover_{boundary}'
    raw = _orders()
    key = f'file_v3_{boundary}'
    source = f'/open-apis/im/v1/messages/{message}/resources/{key}?type=file'
    feishu.workbooks[source] = raw
    payload = _webhook_payload(
        message,
        group,
        'group',
        'post',
        {
            'content': [
                [
                    {'tag': 'text', 'text': 'Calculate commission'},
                    {'tag': 'file', 'file_key': key, 'file_name': '订单.xlsx'},
                ]
            ]
        },
    )

    previous = len(feishu.file_replies)

    def replies():
        sent = feishu.file_replies[previous:]
        assert all(target in (group, message) for target, _ in sent)
        return [key for _, key in sent]

    with _core(tmp_path, port, boundary, interrupt=True) as (first, client):
        with connected_node(client, tmp_path, ('opencode', 'opencode'), peer_script='workflow_acp_peer.py') as node:
            root, headers, runner, _ = node
            shutil.copyfile(UTILS / 'commission_acp_peer.py', root / 'commission_acp_peer.py')
            bot, workflow, child = _provision(client, headers, runner, feishu, group)
            if boundary == 'before':
                _preview(client, headers, workflow, rows)
            assert client.post(f'/bots/{bot}', json=payload).status_code == 200

            def ready_to_compute():
                for route in _routes(rows):
                    assert route.get('status') != 'failed', route.get('reason')
                for _, status, error in _executions(rows):
                    assert status == 'running', error
                # A lost acceptance blocks the caller. In all other cases the
                # next step must commit while the child is still at its prompt.
                return (root / 'prompt').exists() and _progress(rows) == ([] if boundary == 'accepted' else [1])

            _until(ready_to_compute, first, seconds=35)
            [(execution, _, _)] = _executions(rows)
            [(run_id, agent_id, status)] = _runs(rows)
            assert agent_id == child and status == 'running'
            (root / 'continue').touch()

            if boundary == 'revoked':
                _until((tmp_path / 'revoke').is_file, first, seconds=30)
                publication = f'/api/v1/artifacts/producers/agent/{child}/publication'
                _data(client.put(publication, headers=headers, json={'enabled': False}))
                assert not _data(client.get(publication, headers=headers))['enabled']
                (tmp_path / 'revoked').touch()

            def crashed():
                code = first.poll()
                if code is None:
                    for _, status, error in _executions(rows):
                        assert status == 'running', error
                    return False
                assert code == {'accepted': 76, 'before': 74, 'after': 75, 'revoked': 74}[boundary]
                return True

            _until(crashed, seconds=60)
            assert _runs(rows) == [(run_id, child, 'completed')]
            assert _executions(rows) == [(execution, 'running', None)]
            [(serialized,)] = _live_rows(rows, 'continuation')
            checkpoint = json.loads(serialized)
            saved_steps = rows(
                'SELECT node_id FROM workflow_execution_steps WHERE execution_uuid IN '
                "(SELECT uuid FROM workflow_executions WHERE trigger='message') ORDER BY seq",
            )
            expected = ['start'] if boundary == 'accepted' else ['start', 'submit', 'independent']
            assert [name for (name,) in saved_steps] == expected
            assert checkpoint['phase'] == ('sending' if boundary == 'after' else 'ready')
            request_id = checkpoint['assignments']['submit']['request_id']
            assert len(replies()) == int(boundary == 'after')
            assert feishu.resource_requests.count(source) == 1

    [record] = (root / 'observed.jsonl').read_text().splitlines()
    source_digest, published_digest = json.loads(record)
    assert source_digest == hashlib.sha256(raw).hexdigest()
    [source_id] = checkpoint['assignments']['submit']['ids']
    inspect_pair = partial(_published_pair, rows, journey_storage, run_id, source_id, source_digest, published_digest)
    before, objects_before = inspect_pair()

    # No runtime reconnect or child re-execution is necessary to collect a published result.
    with _core(tmp_path, port, boundary) as (second, client):
        assert second.pid != first.pid

        def recovered():
            [(original, status, error)] = _executions(rows)
            assert original == execution
            if status != 'running':
                return status, error

        status, error = _until(recovered, second)
        assert status == ('failed' if boundary in ('after', 'revoked') else 'completed'), error
        detail = _data(client.get(f'{WORKFLOWS}/{workflow}/executions/{execution}', headers=headers))['execution']
        assert not {'continuation', 'lease_token', 'lease_until'}.intersection(detail)
        assert [s['node_id'] for s in detail['steps']] == ['start', 'submit', 'independent', 'collect']
        submitted, receipt = detail['steps'][1]['outputs'], detail['steps'][-1]['outputs']
        assert submitted['request_id'] == request_id and submitted['run_id'] == run_id
        if boundary == 'after':
            assert 'delivery unconfirmed' in error and receipt['delivery'] == 'unconfirmed'
            assert not receipt.get('message_id')
            assert receipt['request_id'] == request_id and receipt['run_id'] == run_id
        elif boundary == 'revoked':
            assert 'no longer authorized' in error
        else:
            assert receipt['request_id'] == request_id and receipt['run_id'] == run_id
            assert receipt['delivery'] == 'delivered' and receipt['message_id'] == 'om_sent'
            assert receipt['status'] == 'completed' and len(receipt['output_artifact_ids']) == 1
        assert client.post(f'/bots/{bot}', json=payload).status_code == 200

        # A successful webhook HTTP ACK precedes dispatch. Wait for durable evidence
        # that the replay traversed the route before inspecting side-effect counts.
        def replay_processed():
            if feishu.resource_requests.count(source) < 2:
                return False
            return any(route.get('target_uuid') == workflow for route in _routes(rows))

        _until(replay_processed, second, seconds=15)

    assert _executions(rows) == [(execution, status, error)]
    assert _runs(rows) == [(run_id, child, 'completed')]
    assert _progress(rows) == [1]
    assert _live_rows(rows, 'continuation,lease_token,lease_until') == [(None, None, None)]
    after, objects_after = inspect_pair()
    assert before == after
    assert objects_after == objects_before
    assert (root / 'observed.jsonl').read_text().splitlines() == [record]
    if boundary != 'revoked':
        assert receipt['output_artifact_ids'] == [before[0]]
    received_digest = None
    if boundary == 'revoked':
        assert not replies()
    else:
        [uploaded] = replies()
        filename, returned = feishu.uploads[uploaded]
        assert filename == 'commission.xlsx'
        received_digest = hashlib.sha256(returned).hexdigest()
        assert received_digest == published_digest
        with zipfile.ZipFile(io.BytesIO(returned)) as book:
            sheet = ET.fromstring(book.read('xl/worksheets/sheet1.xml'))
            assert [int(c.text) for c in sheet.findall('.//{*}v')] == [2, 300, 15]
    record_testsuite_property(
        'workflow-' + boundary,
        json.dumps(
            dict(
                backend=journey_storage.backend,
                objects_before=objects_before,
                objects_after=objects_after,
                event=message,
                execution=execution,
                child=run_id,
                status=status,
                source_sha256=source_digest,
                published_sha256=published_digest,
                received_sha256=received_digest,
                delivery=receipt.get('delivery', 'denied'),
                message_id=receipt.get('message_id'),
                persisted_steps=len(saved_steps),
                deliveries=len(replies()),
                independent_steps=1,
                request_id=request_id,
                interrupted={
                    'accepted': 'lost_acceptance',
                    'before': 'before_attempt',
                    'after': 'after_platform_acceptance',
                    'revoked': 'publication_revoked',
                }[boundary],
            )
        ),
    )
