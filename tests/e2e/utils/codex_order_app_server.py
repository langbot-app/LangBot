"""Deterministic Codex app-server peer for the workbook delivery E2E."""

import hashlib
import io
import json
import os
import sys
import time
import tomllib
import uuid
import zipfile
from pathlib import Path
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

SHEET = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
DOC_REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
REL = 'http://schemas.openxmlformats.org/package/2006/relationships'
CONTENT = 'http://schemas.openxmlformats.org/package/2006/content-types'


def sheet(numbers):
    root = ET.Element('worksheet', xmlns=SHEET)
    rows = ET.SubElement(root, 'sheetData')
    for n, value in enumerate(numbers, 1):
        row = ET.SubElement(rows, 'row', r=str(n))
        cell = ET.SubElement(row, 'c', r=f'A{n}')
        ET.SubElement(cell, 'v').text = str(value)
    return ET.tostring(root)


def order_book(numbers):
    parts = {
        '[Content_Types].xml': (
            f'<Types xmlns="{CONTENT}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>'
        ),
        '_rels/.rels': f'<Relationships xmlns="{REL}"><Relationship Id="rId1" Type="{DOC_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        'xl/workbook.xml': f'<workbook xmlns="{SHEET}" xmlns:r="{DOC_REL}"><sheets><sheet name="Orders" sheetId="1" r:id="rId1"/></sheets></workbook>',
        'xl/_rels/workbook.xml.rels': f'<Relationships xmlns="{REL}"><Relationship Id="rId1" Type="{DOC_REL}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        'xl/worksheets/sheet1.xml': sheet(numbers),
    }
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return stream.getvalue()


def summarize(source, destination):
    with zipfile.ZipFile(source) as original:
        parts = {path: original.read(path) for path in original.namelist()}
    orders = ET.fromstring(parts['xl/worksheets/sheet1.xml'])
    numbers = [int(v.text) for v in orders.iter(f'{{{SHEET}}}v')]
    for path, parent_tag, tag, attrs in (
        (
            'xl/workbook.xml',
            f'{{{SHEET}}}sheets',
            f'{{{SHEET}}}sheet',
            {'name': 'Summary', 'sheetId': '2', f'{{{DOC_REL}}}id': 'rId2'},
        ),
        (
            'xl/_rels/workbook.xml.rels',
            None,
            f'{{{REL}}}Relationship',
            {'Id': 'rId2', 'Type': f'{DOC_REL}/worksheet', 'Target': 'worksheets/sheet2.xml'},
        ),
        (
            '[Content_Types].xml',
            None,
            f'{{{CONTENT}}}Override',
            {
                'PartName': '/xl/worksheets/sheet2.xml',
                'ContentType': 'application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml',
            },
        ),
    ):
        root = ET.fromstring(parts[path])
        ET.SubElement(root.find(parent_tag) if parent_tag else root, tag, attrs)
        parts[path] = ET.tostring(root)
    parts['xl/worksheets/sheet2.xml'] = sheet([sum(numbers)])
    with zipfile.ZipFile(destination, 'w') as archive:
        for name, content in parts.items():
            archive.writestr(name, content)


def main():
    state = Path(os.environ['QA_ORDER_STATE'])
    thread = str(uuid.uuid4())

    def send(**message):
        print(json.dumps({'jsonrpc': '2.0', **message}), flush=True)

    called_tools = []

    def mcp(method, params):
        if method == 'tools/call':
            called_tools.append(params['name'])
        home = Path(os.environ['CODEX_HOME'])
        server = tomllib.loads((home / 'config.toml').read_text())['mcp_servers']['langbot_agent']
        request = Request(
            server['url'],
            data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode(),
            headers={'Content-Type': 'application/json', **server.get('http_headers', server.get('headers', {}))},
        )
        with urlopen(request, timeout=30) as response:
            return json.load(response)

    for line in sys.stdin:
        message = json.loads(line)
        method = message.get('method')
        if method in ('thread/start', 'thread/resume'):
            send(id=message['id'], result={'thread': {'id': thread}})
        elif method == 'turn/start':
            send(id=message['id'], result={})
            send(method='turn/started', params={'threadId': thread})
            text = message['params']['input'][0]['text']
            (state / f'{thread}.prompt').write_text(text)
            entries = json.loads(next(row for row in text.splitlines() if row.startswith('[{')))
            source = Path(entries[0]['path'])
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            output_dir = Path(
                json.loads(
                    next(
                        row.removeprefix('LangBot output directory: ')
                        for row in text.splitlines()
                        if row.startswith('LangBot output directory: ')
                    )
                )
            )
            case = json.loads((state / 'cases.json').read_text())[digest]
            destination = output_dir / 'summary.xlsx'
            summarize(source, destination)
            (output_dir / 'private.txt').write_text('private working notes')
            if case.startswith('pair'):
                (state / f'{case}.ready').touch()
                until = time.monotonic() + 40
                while len(list(state.glob('pair*.ready'))) < 2:
                    if time.monotonic() >= until:
                        raise TimeoutError('The second group never entered its Codex turn')
                    time.sleep(0.05)
            names = [tool['name'] for tool in mcp('tools/list', {})['result']['tools']]
            assert 'deliver_output_file' in names, names
            response = mcp('tools/call', {'name': 'deliver_output_file', 'arguments': {'filename': destination.name}})
            record = {
                'case': case,
                'input_digest': digest,
                'called_tools': called_tools,
                'input_path': str(source),
                'output_path': str(destination),
                'response': response,
                'output_digest': hashlib.sha256(destination.read_bytes()).hexdigest(),
            }
            (state / f'{case}.json').write_text(json.dumps(record))
            if case == 'cancel':
                send(method='turn/completed', params={'threadId': thread, 'turn': {'status': 'interrupted'}})
                continue
            send(
                method='item/completed',
                params={
                    'threadId': thread,
                    'item': {'id': thread, 'type': 'agentMessage', 'phase': 'final_answer', 'text': 'Workbook ready'},
                },
            )
            send(method='turn/completed', params={'threadId': thread, 'turn': {'status': 'completed'}})
        elif 'id' in message:
            send(id=message['id'], result={})


if __name__ == '__main__':
    main()
