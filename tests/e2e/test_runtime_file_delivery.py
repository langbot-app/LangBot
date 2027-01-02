"""Round-trip real Runner attachments through Core, lbctl and a local Feishu peer."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from tests.e2e.test_codex_video_delivery import (
    VIDEO_BYTES,
    _assert_workbook,
    _create_runner_bot,
    _data,
    _peak_rss,
    _tree_peaks,
    _wait,
    _webhook_payload,
    feishu,  # noqa: F401
)
from tests.e2e.utils.runner_runtime import init_and_auth, wait_for_runner

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not os.environ.get('LANGBOT_TEST_LBCTL'), reason='requires the paired lbctl binary'),
]


def _expected_failures(directory, case, started, reason, *patterns):
    # Limit each injected failure to one matching entry during that request.
    with (directory / 'expected-errors.jsonl').open('a') as log:
        for pattern in patterns:
            record = dict(
                case=case,
                reason=reason,
                pattern=pattern,
                max_count=1,
                not_before=started.isoformat(),
                not_after=datetime.now(timezone.utc).isoformat(),
            )
            print(json.dumps(record), file=log)


@pytest.fixture
def runtime_node(runner_client, runner_e2e_tmpdir, request):
    with connected_node(runner_client, runner_e2e_tmpdir, request.param) as node:
        yield node


@contextmanager
def connected_node(runner_client, runner_e2e_tmpdir, program, *, peer_script='file_acp_peer.py'):
    binary = os.environ.get('LANGBOT_TEST_LBCTL')
    root = runner_e2e_tmpdir / uuid.uuid4().hex
    workspace = root / 'workspace'
    workspace.mkdir(parents=True)
    client = runner_client
    token = init_and_auth(client)
    headers = {'Authorization': f'Bearer {token}'}
    key = _data(
        client.post('/api/v1/apikeys', headers=headers, json={'name': root.name, 'scopes': ['runtime.operate']})
    )['key']['key']
    harness, command = program
    peer = root / command
    source = Path(__file__).parent / 'utils'
    peer.write_text(f'#!{sys.executable}\n' + (source / peer_script).read_text())
    peer.chmod(0o700)
    shutil.copyfile(source / 'codex_order_app_server.py', root / 'codex_order_app_server.py')
    policy = root / 'policy.json'
    policy.write_text(json.dumps({'root': str(workspace), 'executables': {command: str(peer)}}))
    env = {**os.environ, 'LBCTL_NO_UPDATE_CHECK': '1', 'LANGBOT_TELEMETRY': '0'}
    subprocess.run(
        [binary, 'runtime', 'trust', harness, '--policy', policy, '--yes'],
        check=True,
        env=env,
        capture_output=True,
        timeout=15,
    )
    runner_id = f'runtime:{root.name}/{harness}'
    with (root / 'daemon.log').open('wb') as log:
        proc = subprocess.Popen(
            [
                binary,
                'runtime',
                '--endpoint',
                str(client.base_url).rstrip('/'),
                '--runtime-id',
                root.name,
                '--policy',
                policy,
                '--api-key-stdin',
            ],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
            env=env,
        )
        try:
            proc.stdin.write((key + '\n').encode())
            proc.stdin.close()
            assert runner_id in wait_for_runner(client, token, timeout=15, runner_id=runner_id)
            yield root, headers, runner_id, proc
        finally:
            proc.terminate()
            try:
                proc.wait(8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


@pytest.mark.parametrize('runtime_node', [('codex', 'codex-acp')], indirect=True)
@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='reads /proc')
# The legacy adapter only routes messages to pipelines.
@pytest.mark.parametrize(
    ('adapter', 'target'), [('lark-omni', 'pipeline'), ('lark-omni', 'agent'), ('lark', 'pipeline')]
)
def test_feishu_video_reaches_the_runtime_workspace(
    runner_client,
    runner_e2e_tmpdir,
    runner_langbot_process,
    feishu,  # noqa: F811
    runtime_node,
    adapter,
    target,
):
    client = runner_client
    root, headers, runner_id, daemon = runtime_node
    workspace = root / 'workspace'
    log, hold = root / 'turns.jsonl', root / 'hold'
    bot = _create_runner_bot(client, headers, {'timeout': 120}, feishu, adapter, target, 'Video', runner_id=runner_id)

    sequence = iter(range(1000))

    def send(message_type, content, parent=None):
        identity = f'om_{adapter.replace("-", "")}{target}{next(sequence)}'
        payload = _webhook_payload(identity, 'oc_1', 'p2p', message_type, content, parent)
        errors = []

        def post():
            response = client.post(f'/bots/{bot}', json=payload)
            if response.status_code != 200:
                errors.append(response.text)

        thread = threading.Thread(target=post)
        thread.start()
        return identity, thread, errors

    def turns():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def finished(count):
        return _wait(lambda: turns() if len(turns()) >= count else None, 90)

    before = _tree_peaks(runner_langbot_process.process.pid)
    core_before = before[runner_langbot_process.process.pid]

    # The user quotes the video while the first turn is active.
    hold.touch()
    requested = len(feishu.resource_requests)
    video_id, first, errors = send('media', feishu.video())
    _wait(lambda: len(feishu.resource_requests) > requested)
    time.sleep(2.5)
    _, second, more_errors = send('text', {'text': 'review this clip'}, parent=video_id)
    result = finished(2)
    for thread in (first, second):
        thread.join(60)
    assert not errors and not more_errors
    hold.unlink()

    expected = feishu.digest()
    by_review = {('review' in turn['text']): turn for turn in result}
    assert set(by_review) == {True, False}, result
    for turn in result:
        (item,) = turn['files']
        assert item['sha256'] == expected and item['size'] == VIDEO_BYTES, item
        path = Path(item['path'])
        assert path.is_relative_to(workspace)
        assert path.parent.name.startswith('.lbctl-inbox-')
        assert item['mode'] == 0o600
        _wait(lambda: not path.exists())
    assert by_review[True]['files'][0]['path'] != by_review[False]['files'][0]['path']
    # Both entry points must serialize follow-ups in the same session.
    assert by_review[True]['started'] >= by_review[False]['ended']
    # One download per message: nothing is fetched when the event is received.
    assert len(feishu.resource_requests) - requested == 2
    assert all(f'/messages/{video_id}/resources/' in path for path in feishu.resource_requests[requested:])

    # A refused attachment download fails the run before starting the ACP process.
    # In particular, a partial or empty file must never be handed to an Agent.
    started = datetime.now(timezone.utc)
    feishu.fail = True
    try:
        _, third, errors = send('media', feishu.video())
        third.join(90)
        assert not third.is_alive() and not errors

        def failed():
            from contextlib import closing

            with closing(sqlite3.connect(runner_e2e_tmpdir / 'data/langbot.db')) as db:
                return db.execute("SELECT 1 FROM agent_run WHERE bot_id=? AND status='failed'", (bot,)).fetchone()

        _wait(failed)
        assert len(turns()) == 2
        assert not list(workspace.rglob('.lbctl-inbox-*'))
    finally:
        feishu.fail = False
    _wait(lambda: len([m for m in feishu.sent if 'QA done' in json.dumps(m)]) >= 2)
    core_growth = _peak_rss(runner_langbot_process.process.pid) - core_before
    runtime_peaks = {pid: peak // 2**20 for pid, peak in _tree_peaks(daemon.pid).items()}
    print(
        f'EVIDENCE {adapter}/{target}: sha256={expected[:16]} core_peak_growth_mib={core_growth // 2**20} '
        f'runtime_peaks_mib={runtime_peaks}'
    )
    # Two 60 MiB transfers must not be buffered whole in Core.
    assert core_growth < 120 * 2**20
    open_spools = [
        link
        for link in (
            os.readlink(fd)
            for fd in Path(f'/proc/{runner_langbot_process.process.pid}/fd').iterdir()
            if fd.is_symlink()
        )
        if 'langbot-input-' in link or re.match(r'/.*/#\d+ \(deleted\)', link)
    ]
    assert not open_spools
    if target == 'pipeline':
        # The run ledger is updated before the pipeline finishes checking the output.
        log = runner_e2e_tmpdir / 'langbot.stdout.log'
        _wait(lambda: any('_check_output' in line and runner_id in line for line in log.read_text().splitlines()))
        failure = 'Agent runner runtime:*/codex execution failed: Local execution failed'
        _expected_failures(
            runner_e2e_tmpdir,
            adapter,
            started,
            'Feishu refused the video input before the child started.',
            'core|CORE.PIPELINE|_check_output||' + failure,
            'core|CORE.PIPELINE|handle||Conversation(*) Request Failed:*RunnerExecutionError: ' + failure,
        )


@pytest.mark.parametrize(
    ('runtime_node', 'target'),
    [
        (('codex', 'codex-acp'), 'pipeline'),
        (('codex', 'codex-acp'), 'agent'),
        (('opencode', 'opencode'), 'pipeline'),
        (('claude-code', 'claude-agent-acp'), 'agent'),
        (('gemini', 'gemini'), 'pipeline'),
        (('kimi', 'kimi'), 'agent'),
    ],
    indirect=['runtime_node'],
)
def test_workbooks_return_to_their_groups_without_box(runner_client, runner_e2e_tmpdir, feishu, runtime_node, target):  # noqa: F811
    from contextlib import closing
    from concurrent.futures import ThreadPoolExecutor
    from tests.e2e.utils import codex_order_app_server as orders

    root, headers, runner_id, _ = runtime_node
    qs = {
        'pair_a': ([17, 12, 5], 34),
        'pair_b': ([203, 9], 212),
        'cancel': ([19, 10], 29),
        'refused': ([61, 2], 63),
    }
    core_log = runner_e2e_tmpdir / 'langbot.stdout.log'
    assert 'Box runtime disabled by config' in core_log.read_text()
    inputs = {case: orders.order_book(numbers) for case, (numbers, _) in qs.items()}
    inputs_by_digest = {hashlib.sha256(data).hexdigest(): case for case, data in inputs.items()}
    (root / 'cases.json').write_text(json.dumps(inputs_by_digest))

    client = runner_client
    box_status = _data(client.get('/api/v1/box/status', headers=headers))
    assert box_status['enabled'] is False and box_status['available'] is False

    bot = _create_runner_bot(
        client, headers, {'timeout': 100}, feishu, 'lark-omni', target, 'Orders', runner_id=runner_id
    )

    def group(case):
        return f'oc_{root.name}_{case}'

    def source_id(case):
        return f'om_{root.name}_{case}'

    def post(case):
        message_id = source_id(case)
        key = f'file_v3_{case}'
        feishu.workbooks[f'/open-apis/im/v1/messages/{message_id}/resources/{key}?type=file'] = inputs[case]
        payload = _webhook_payload(
            message_id, group(case), 'group', 'file', {'file_key': key, 'file_name': '订单.xlsx'}
        )
        result = client.post(f'/bots/{bot}', json=payload, timeout=125)
        assert result.status_code == 200, result.text

    def replies(case):
        return [key for to, key in feishu.file_replies if to in {source_id(case), group(case)}]

    def record(case):
        # The channel may receive a direct reply before the CLI has returned to the peer.
        path = root / f'{case}.json'
        _wait(path.is_file)
        return json.loads(path.read_text())

    def terminal_run(case):
        db = runner_e2e_tmpdir / 'data' / 'langbot.db'
        with closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True)) as connection:
            row = connection.execute(
                "SELECT status, status_reason FROM agent_run WHERE conversation_id=? AND status IN ('completed', 'failed', 'cancelled')",
                (f'group_{group(case)}',),
            ).fetchone()
        return row

    # Both ACP turns wait at a barrier after reading different files with the same name.
    with ThreadPoolExecutor(max_workers=2) as workers:
        for result in [workers.submit(post, case) for case in ('pair_a', 'pair_b')]:
            result.result()
    for case in ('pair_a', 'pair_b'):
        (key,) = _wait(lambda: replies(case))
        name, returned = feishu.uploads[key]
        observed = record(case)
        assert name == 'summary.xlsx'
        assert observed['input_digest'] == hashlib.sha256(inputs[case]).hexdigest()
        assert observed['output_digest'] == hashlib.sha256(returned).hexdigest()
        assert Path(observed['input_path']).name.endswith('-订单.xlsx')
        assert observed['reply_status'] == ('delivered' if target == 'agent' else 'queued')
        _assert_workbook(inputs[case], returned, qs[case][1])
    assert record('pair_a')['input_path'] != record('pair_b')['input_path']
    assert record('pair_a')['output_path'] != record('pair_b')['output_path']

    # Uploading a file does not deliver it if the Agent is interrupted before selecting it.
    post('cancel')
    _wait(lambda: (root / 'cancel.json').is_file())
    _wait(lambda: not Path(record('cancel')['output_path']).exists())
    assert not replies('cancel')

    status, _ = _wait(lambda: terminal_run('cancel'))
    assert status == 'cancelled'

    feishu.reject_replies.update([source_id('refused'), group('refused')])
    accepted_before = len([m for m in feishu.sent if m.get('msg_type') == 'file'])
    log_offset = core_log.stat().st_size
    started = datetime.now(timezone.utc)
    post('refused')
    _wait(lambda: replies('refused'))
    _wait(lambda: not Path(record('refused')['output_path']).exists())
    assert len([m for m in feishu.sent if m.get('msg_type') == 'file']) == accepted_before
    status, reason = _wait(lambda: terminal_run('refused'))

    if target == 'agent':
        assert status == 'failed' and record('refused')['reply_status'] == 'rejected', (status, reason)
    else:
        assert status in ('failed', 'cancelled'), (status, reason)
        # The pipeline logs its channel exception after cancellation is recorded in agent_run.
        expected = [
            f'Lark reply_message failed: 230001 QA channel refused delivery to {destination}'.encode()
            for destination in (source_id('refused'), group('refused'))
        ]

        def logged_refusal():
            with core_log.open('rb') as log:
                log.seek(log_offset)
                errors = log.read()
            return any(errors.count(message) >= 2 for message in expected)

        _wait(logged_refusal)
    if target == 'agent':
        # The peer checks the exact HTTP status. A server traceback still blocks CI.
        patterns = ['core|CORE.HTTP|access||POST /api/v1/runtimes/runs/*/reply.files 5xx']
    else:
        patterns = [
            'core|CORE.PIPELINE|_process_query_body||'
            + prefix
            + '*Lark reply_message failed: # QA channel refused delivery to *_refused'
            for prefix in ('Error processing query', 'Traceback:')
        ]
    _expected_failures(runner_e2e_tmpdir, source_id('refused'), started, 'Feishu rejected summary.xlsx.', *patterns)
    assert all(name != 'private.txt' for name, _ in feishu.uploads.values())
