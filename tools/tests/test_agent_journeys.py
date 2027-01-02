"""Daily needs actual object and delivery evidence for every interruption point."""

import copy
import json
from pathlib import Path
from xml.etree import ElementTree as ET

import unittest
import tempfile
import yaml

from tools.verify_agent_journeys import RECOVERY, verify

ROOT = Path(__file__).resolve().parents[2]


class AgentJourneyAcceptance(unittest.TestCase):
    def test_full_daily_runs_the_storage_matrix(self):
        daily = yaml.safe_load((ROOT / '.github/workflows/daily-endurance.yml').read_text())
        lane = daily['jobs']['persistence-runtime']
        assert 'schedule' in lane['with']['uploaded_artifacts']
        workflow = yaml.safe_load((ROOT / lane['uses']).read_text())
        steps = workflow['jobs']['persistence-runtime']['steps']
        build = next(s for s in steps if s.get('id') == 'journey-cli')
        assert 'inputs.uploaded_artifacts' in build['if'] and build['uses'] == './.github/actions/build-lbctl'
        # A manual run may select a different CLI. Scheduled checks must test
        # the same immutable client on both storage backends.
        pin = build['with']['ref']
        self.assertRegex(pin, r'^[0-9a-f]{40}$')
        files = yaml.safe_load((ROOT / '.github/workflows/remote-runner-files.yml').read_text())
        client = next(s for s in files['jobs']['file-exchange']['steps'] if s.get('id') == 'lbctl')
        self.assertEqual(client['with']['ref'], "${{ inputs.lbctl_ref || '" + pin + "' }}")
        job = next(s for s in steps if 'tools.verify_agent_journeys' in s.get('run', ''))
        assert job['env']['LANGBOT_JOURNEY_BACKEND'] == 'postgres-minio'
        assert 'steps.journey-cli.outputs.binary' in job['env']['LANGBOT_TEST_LBCTL']
        assert 'continue-on-error' not in job
        for name in ('test_agent_file_journey.py', 'test_workflow_agent_recovery.py', 'log_scan', '--junitxml='):
            assert name in job['run']

    def test_junit_requires_physical_evidence(self):
        for mutation in [
            'none',
            'skipped',
            'default_backend',
            'absent',
            'changed',
            'resent',
            'empty',
            'mismatched',
            'revoked',
            'draft',
            'wrong_caller',
            'double_read',
            'missing_replay',
            'excessive_replay',
        ]:
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as root:
                self.check_fixture(Path(root), mutation)

    def check_fixture(self, tmp_path, mutation):
        suite = ET.Element('testsuite')
        properties = ET.SubElement(suite, 'properties')
        for name in ('direct', 'docker', *RECOVERY):
            case = ET.SubElement(suite, 'testcase', name=name)
            objects = {key: {'artifact_id': key, 'size': 32, 'sha256': key} for key in ('source', 'published')}
            row = {'backend': 'postgres-minio', 'source_sha256': 'source', 'received_sha256': 'published'}
            if name in RECOVERY:
                status, delivery, count = RECOVERY[name]
                row.update(
                    status=status,
                    delivery=delivery,
                    deliveries=count,
                    independent_steps=1,
                    objects_before=objects,
                    objects_after=copy.deepcopy(objects),
                    published_sha256='published',
                    received_sha256='published' if count else None,
                )
            else:
                row.update(
                    objects=objects,
                    verified_sha256='published',
                    executions=1,
                    replies=1,
                    source_reads=1,
                    replay_source_reads=int(name == 'direct'),
                    dispatch='host',
                    draft_visible=False,
                )
                if mutation == 'double_read':
                    row['source_reads'] = 2
                if mutation == 'missing_replay':
                    del row['replay_source_reads']
                if mutation == 'excessive_replay':
                    row['replay_source_reads'] = 2
                if mutation == 'draft':
                    row['draft_visible'] = True
                if mutation == 'wrong_caller':
                    row['dispatch'] = 'model'
            if name == 'workflow-after':
                if mutation == 'skipped':
                    ET.SubElement(case, 'skipped')
                if mutation == 'default_backend':
                    row['backend'] = 'sqlite'
                if mutation == 'absent':
                    continue
                if mutation == 'changed':
                    row['objects_after']['source']['artifact_id'] = 'another'
                if mutation == 'resent':
                    row['deliveries'] = 2
            if name == 'docker':
                if mutation == 'empty':
                    row['objects']['published']['size'] = 0
                if mutation == 'mismatched':
                    row['received_sha256'] = 'different'
            if name == 'workflow-revoked' and mutation == 'revoked':
                row['received_sha256'] = 'published'
            ET.SubElement(properties, 'property', name=name, value=json.dumps(row))
        report = tmp_path / 'fixture.xml'
        ET.ElementTree(suite).write(report)
        if mutation == 'none':
            verify(report)
        else:
            with self.assertRaises(ValueError):
                verify(report)
