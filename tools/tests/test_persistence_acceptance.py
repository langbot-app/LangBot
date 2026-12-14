"""Exercise the Daily Artifact selection and JUnit gate without starting the storage services."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]


class PersistenceAcceptanceTests(unittest.TestCase):
    def test_artifact_gc_requires_both_backends_and_complete_evidence(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/persistence-acceptance.yml').read_text())
        steps = workflow['jobs']['persistence-runtime']['steps']
        step = next(step for step in steps if 'artifact-gc.xml' in step.get('run', ''))
        self.assertEqual(step['if'], 'inputs.uploaded_artifacts')
        self.assertFalse(step.get('continue-on-error', False))
        upload = next(step for step in steps if step.get('name') == 'Upload persistence and Runtime evidence')
        self.assertIn('.qa/persistence-runtime/*.xml', upload['with']['path'])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = root / '.qa/persistence-runtime/artifact-gc.xml'
            report.parent.mkdir(parents=True)

            def run():
                capture = 'uv() { printf "%s\\n" "$@" > args; }\n'
                return subprocess.run(
                    ['bash', '-e', '-c', capture + step['run']],
                    cwd=root,
                    env={**os.environ, 'PYTHONPATH': str(ROOT)},
                    capture_output=True,
                    text=True,
                )

            self.assertNotEqual(run().returncode, 0)
            args = (root / 'args').read_text().splitlines()
            self.assertEqual(args[:3], ['run', '--no-sync', 'pytest'])
            self.assertIn('xfail_strict=true', args)
            self.assertIn('--junitxml=.qa/persistence-runtime/artifact-gc.xml', args)
            nodes = [arg for arg in args if '::' in arg]
            cases = {node.partition('[')[0] for node in nodes}
            required = {
                'test_gc_checks_existing_content_references_before_deleting_bytes',
                'test_read_lease_blocks_delete_and_gc_without_pinning_retention',
                'test_upload_download_survives_core_replacement',
            }
            self.assertLessEqual(required, {case.split('::')[-1] for case in cases})
            self.assertCountEqual(
                nodes, [f'{case}[{backend}]' for case in cases for backend in ('postgres-database', 'postgres-minio')]
            )

            passing = '<testcase name="ok"/>'
            for last in ('', '<testcase name="unavailable"><skipped/></testcase>', passing):
                with self.subTest(last=last):
                    report.write_text('<testsuite>' + passing * (len(nodes) - 1) + last + '</testsuite>')
                    result = run()
                    self.assertEqual(result.returncode == 0, last == passing, result.stderr)
