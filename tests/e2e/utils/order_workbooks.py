"""Workbook fixtures shared by HTTP and lbctl file tests."""

import io
import zipfile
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
