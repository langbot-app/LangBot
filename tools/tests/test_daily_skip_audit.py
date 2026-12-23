"""Daily must fail closed for missing or substituted JUnit evidence."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from xml.etree import ElementTree as ET

import yaml

from scripts.gates import audit_daily_skips as gate


def write(path, *cases):
    path.parent.mkdir(parents=True, exist_ok=True)
    suite = ET.Element('testsuite')
    for key, *skip in cases:
        classname, name = key.split('::')
        case = ET.SubElement(suite, 'testcase', classname=classname, name=name)
        if skip:
            ET.SubElement(case, 'skipped', type=skip[0], message=skip[1])
    ET.ElementTree(suite).write(path)


class DailySkipAuditTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tmp_path = self.reports = Path(directory.name)
        for pattern, names in gate.RECEIPTS.items():
            for name in names:
                write(tmp_path / pattern.replace('*', '1') / name, ('fixture::other',))
        write(
            tmp_path / 'integration-results/integration-results.xml',
            ('storage::copy[minio]', 'pytest.skip', 'needs MinIO'),
            *((key, 'pytest.skip', 'requires three live backends') for key in gate.DEDICATED),
        )
        write(
            tmp_path / 'core-test-results-3.14-1/core-unit-results.xml',
            *((key, 'pytest.xfail', 'SQL NULL is excluded by != and NOT IN') for key in gate.EXPECTED_FAILURES),
        )
        write(
            tmp_path / 'frontend-browser-1/frontend-junit.xml',
            ('workflow.spec.ts::create',),
            ('schedules.spec.ts::edit',),
        )
        write(tmp_path / 'daily-persistence-runtime-1-1/storage-backends.xml', ('storage::copy[minio]',))

    def test_keeps_dedicated_and_expected_failures_separate(self):
        reports = self.reports
        result = gate.audit(reports, ['3.14'])
        self.assertFalse(result['errors'])
        self.assertEqual(result['counts'], {'covered': 1, 'dedicated_not_run': 12, 'xfail': 2})
        self.assertTrue(gate.audit(reports, ['3.11', '3.14'])['errors'])
        self.assertTrue(gate.audit(reports, [])['errors'])

    def test_latest_attempt_must_execute_the_same_parameter(self):
        for cases in (
            (),
            (('storage::copy[database]',),),
            (('storage::copy[minio]', 'pytest.skip', 'requires MinIO'),),
            (('storage::copy[minio]',), ('storage::copy[minio]',)),
        ):
            with self.subTest(cases=cases):
                write(self.reports / 'daily-persistence-runtime-1-2/storage-backends.xml', *cases)
                self.assertTrue(gate.audit(self.reports, ['3.14'])['errors'])

    def test_no_broad_exemptions_for_backend_skips_or_xfails(self):
        reports = self.reports
        write(
            reports / 'integration-results/integration-results.xml',
            (
                gate.WORKSPACE + 'test_live_workspace_limits_snapshot_capacity_timeout_and_kernel[docker]',
                'pytest.skip',
                'requires three live backends',
            ),
            (next(iter(gate.DEDICATED)), 'pytest.skip', 'unrelated failure'),
            ('storage::copy[minio]', 'pytest.xfail', 'unexpected'),
        )
        self.assertEqual(gate.audit(reports, ['3.14'])['counts']['unresolved'], 3)

    def test_malformed_missing_and_partial_receipts(self):
        reports = self.reports
        (reports / 'daily-supplemental/audio.xml').unlink()
        (reports / 'daily-windows-host/windows-host.xml').write_text('<truncated>')
        write(reports / 'frontend-browser-1/frontend-junit.xml', ('workflow.spec.ts::create',))
        errors = gate.audit(reports, ['3.14'])['errors']
        for name in ('audio.xml', 'windows-host.xml', 'schedules.spec.ts'):
            self.assertTrue(any(name in error for error in errors))

    def test_independent_daily_steps_remain_required(self):
        workflows = Path(__file__).resolve().parents[2] / '.github/workflows'
        daily = yaml.safe_load((workflows / 'daily-endurance.yml').read_text())['jobs']
        self.assertTrue({'skip-audit', 'supplemental'} <= set(daily['verdict']['needs']))
        self.assertTrue('supplemental' in daily['skip-audit']['needs'])
        renderer = yaml.safe_load((workflows / 'workflow-e2e.yml').read_text())['jobs']['renderer-e2e']
        self.assertTrue(not renderer.get('needs') and not renderer.get('if'))
        steps = {step.get('name'): step for step in renderer['steps']}
        self.assertTrue('Start test renderer' in steps)
        for name in ('Run renderer full-stack tests', 'Check renderer logs'):
            condition = steps[name]['if']
            self.assertTrue(
                '!cancelled()' in condition and 'success()' not in condition and 'steps.workflows' not in condition
            )
            self.assertTrue(not steps[name].get('continue-on-error'))
