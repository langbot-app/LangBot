"""Deterministic ACP peer for the paired lbctl file transport tests."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from codex_order_app_server import summarize

ROOT = Path(__file__).parent


def send(**message):
    print(json.dumps({'jsonrpc': '2.0', **message}), flush=True)


def cli(*args):
    result = subprocess.run([os.environ['LBCTL_BIN'], 'run', *args, '-o', 'json'], capture_output=True, timeout=25)
    return result.returncode, json.loads(result.stdout)


def workbook(source, digest):
    case = json.loads((ROOT / 'cases.json').read_text())[digest]
    output = source.parent / 'summary.xlsx'
    summarize(source, output)
    (output.parent / 'private.txt').write_text('private working notes')
    if case.startswith('pair'):
        (ROOT / f'{case}.ready').touch()
        until = time.monotonic() + 40
        while len(list(ROOT.glob('pair*.ready'))) < 2:
            assert time.monotonic() < until, 'The two workspaces never ran concurrently'
            time.sleep(0.05)

    code, result = cli('output', 'upload', str(output.relative_to(Path.cwd())), '--upload-id', 'summary')
    assert code == 0
    status = 'not requested'
    if case != 'cancel':
        code, response = cli('reply', 'files', result['data']['file']['id'])
        if code:
            assert response['error']['http_status'] == 502, response
        status = 'rejected' if code else response['data']['status']
    record = {
        'input_digest': digest,
        'output_digest': hashlib.sha256(output.read_bytes()).hexdigest(),
        'input_path': str(source),
        'output_path': str(output),
        'reply_status': status,
    }
    path = ROOT / f'{case}.json'
    path.with_suffix('.tmp').write_text(json.dumps(record))
    path.with_suffix('.tmp').replace(path)
    if status == 'rejected':
        raise RuntimeError('File reply rejected')
    return case == 'cancel'


def prompt(text):
    started = time.time()
    (source,) = Path(os.environ['LBCTL_RUN_SKILL']).parent.glob('01-*')
    assert str(source.relative_to(Path.cwd())) in text
    with source.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    if (ROOT / 'cases.json').exists():
        return workbook(source, digest)
    if (ROOT / 'hold').exists() and 'review' not in text:
        time.sleep(8)
    info = dict(path=str(source), size=source.stat().st_size, mode=source.stat().st_mode & 0o777, sha256=digest)
    with (ROOT / 'turns.jsonl').open('a') as log:
        log.write(json.dumps(dict(text=text, files=[info], started=started, ended=time.time())) + '\n')
    return False


if __name__ == '__main__':
    for line in sys.stdin:
        request = json.loads(line)
        method = request['method']
        if method == 'initialize':
            result = {'protocolVersion': 1, 'agentCapabilities': {'loadSession': True}}
        elif method in ('session/new', 'session/load'):
            result = {'sessionId': 'file-test'}
        elif method == 'session/prompt':
            cancelled = prompt(request['params']['prompt'][0]['text'])
            if not cancelled:
                send(
                    method='session/update',
                    params={
                        'sessionId': 'file-test',
                        'update': {
                            'sessionUpdate': 'agent_message_chunk',
                            'content': {'type': 'text', 'text': 'QA done'},
                        },
                    },
                )
            result = {'stopReason': 'cancelled' if cancelled else 'end_turn'}
        else:
            raise AssertionError(method)
        send(id=request['id'], result=result)
