"""Offline ACP peer. The rate comes from the approved task, amounts from lbctl's inbox."""

import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile
from xml.etree import ElementTree as ET

from codex_order_app_server import SHEET, sheet


def cli(*args, denied=False):
    proc = subprocess.run([os.environ['LBCTL_BIN'], 'run', *args, '-o', 'json'], capture_output=True, timeout=20)
    assert (proc.returncode != 0) == denied, args[:2]
    if not denied:
        return json.loads(proc.stdout)['data']


def calculate(prompt):
    grants = cli('resources', 'list')
    assert grants['output_commit'] and not grants['output_reply']
    assert prompt.count('commission-v3') == 1
    percent = int(re.search(r'paid=(\d+)%', prompt)[1])
    (source,) = Path(os.environ['LBCTL_RUN_SKILL']).parent.glob('01-*')
    data = source.read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        parts = {name: book.read(name) for name in book.namelist()}
    amounts = []
    for row in ET.fromstring(parts['xl/worksheets/sheet1.xml']).iter(f'{{{SHEET}}}row'):
        value, paid = [int(v.text) for v in row.iter(f'{{{SHEET}}}v')]
        if paid:
            amounts.append(value)
    parts['xl/worksheets/sheet1.xml'] = sheet([len(amounts), sum(amounts), sum(amounts) * percent // 100])
    with zipfile.ZipFile('commission.xlsx', 'w') as output:
        for name, content in parts.items():
            output.writestr(name, content)
    Path('draft.txt').write_text('unpublished')
    cli('output', 'upload', 'draft.txt', '--upload-id', 'draft')
    file = cli('output', 'upload', 'commission.xlsx', '--upload-id', 'commission')['file']
    cli('reply', 'files', file['id'], denied=True)
    cli('output', 'commit', file['id'])
    with (Path(__file__).parent / 'observed.jsonl').open('a') as log:
        log.write(json.dumps([hashlib.sha256(data).hexdigest(), file['digest']]) + '\n')


def send(**payload):
    print(json.dumps({'jsonrpc': '2.0', **payload}), flush=True)


for line in sys.stdin:
    request = json.loads(line)
    method = request['method']
    if method == 'initialize':
        result = {'protocolVersion': 1, 'agentCapabilities': {}}
    elif method == 'session/new':
        result = {'sessionId': 'commission'}
    elif method == 'session/prompt':
        calculate(request['params']['prompt'][0]['text'])
        send(
            method='session/update',
            params={
                'sessionId': 'commission',
                'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'Published'}},
            },
        )
        result = {'stopReason': 'end_turn'}
    else:
        raise AssertionError(method)
    send(id=request['id'], result=result)
