"""Require the complete PostgreSQL/MinIO Agent file and Workflow restart matrix."""

import argparse
import json
from pathlib import Path
from xml.etree import ElementTree

from tools.verify_junit import verify_report

RECOVERY = {
    'workflow-accepted': ('completed', 'delivered', 1),
    'workflow-before': ('completed', 'delivered', 1),
    'workflow-after': ('failed', 'unconfirmed', 1),
    'workflow-revoked': ('failed', 'denied', 0),
}


def verify(path: Path):
    cases = {'direct', 'docker', *RECOVERY}
    if verify_report(path) != len(cases):
        raise ValueError('Expected two Agent and four Workflow recovery cases')
    for prop in ElementTree.parse(path).iter('property'):
        name = prop.get('name')
        if name not in cases:
            raise ValueError('Duplicate or unexpected journey evidence')
        cases.remove(name)
        row = json.loads(prop.attrib['value'])
        if row['backend'] != 'postgres-minio':
            raise ValueError(f'{name} did not use PostgreSQL and MinIO')
        if name in RECOVERY:
            if (row['status'], row['delivery'], row['deliveries']) != RECOVERY[name] or row['independent_steps'] != 1:
                raise ValueError(f'{name} failed delivery reconciliation')
            objects = row['objects_before']
            if objects != row['objects_after']:
                raise ValueError(f'{name} changed a durable object on resume')
            digest = row['published_sha256']
        else:
            objects = row['objects']
            digest = row['verified_sha256']
            if row.get('dispatch') != 'host' or row['draft_visible'] is not False or row['source_reads'] != 1:
                raise ValueError(f'{name} failed Host input or publication checks')
            if row.get('replay_source_reads') not in (0, 1):
                raise ValueError(f'{name} missing or excessive replay reads')
            if row['executions'] != 1 or row['replies'] != 1:
                raise ValueError(f'{name} repeated execution or delivery')
        if (
            objects['published']['sha256'] != digest
            or objects['source']['sha256'] != row['source_sha256']
            or not all(objects[k]['size'] > 0 and objects[k]['artifact_id'] for k in ('source', 'published'))
            or row['received_sha256'] != (None if name == 'workflow-revoked' else digest)
        ):
            raise ValueError(f'{name} has inconsistent Artifact or delivery evidence')
    if cases:
        raise ValueError(f'Missing storage evidence for {sorted(cases)}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    verify(parser.parse_args().report)
    print('Two Agent journeys and four Workflow restarts verified on PostgreSQL and MinIO.')
