"""Exercise the two image handoff steps without a Docker daemon or registry."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / '.github/workflows'
SHA = 'a' * 40
DIGEST = 'sha256:' + 'b' * 64


def steps(name, job):
    return yaml.safe_load((WORKFLOWS / name).read_text())['jobs'][job]['steps']


class DevImageDigestTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.envfile = self.root / 'env'
        self.reference = self.root / 'image-reference' / 'langbot-image.txt'
        self.reference.parent.mkdir()
        build = steps('build-dev-image.yaml', 'build-dev-image')
        test = steps('test-dev-image.yaml', 'test-dev-image')
        self.record = next(s['run'] for s in build if s.get('name') == 'Record image digest')
        self.pin = next(s['run'] for s in test if s.get('name') == 'Pin the triggering image')
        self.env = {
            'PATH': os.defpath,
            'RUNNER_TEMP': str(self.root),
            'GITHUB_STEP_SUMMARY': str(self.root / 'summary'),
            'GITHUB_SHA': SHA,
            'DIGEST': DIGEST,
            'TAGS': 'rockchin/langbot:master',
            'EXPECTED_SHA': SHA,
            'GITHUB_ENV': str(self.envfile),
            'COMPOSE_FILE': 'docker-compose.yaml:compose.ci.yaml',
        }

    def execute(self, script):
        return subprocess.run(
            ['bash', '-eo', 'pipefail', '-c', script], cwd=self.root, env=self.env, capture_output=True
        )

    def test_core_and_runtime_share_triggering_digest(self):
        build = self.execute(self.record)
        self.assertEqual(build.returncode, 0, build.stderr)
        (self.root / 'langbot-image.txt').rename(self.reference)
        test = self.execute(self.pin)
        self.assertEqual(test.returncode, 0, test.stderr)
        image = 'rockchin/langbot@' + DIGEST
        self.assertEqual(
            self.envfile.read_text().splitlines(),
            ['COMPOSE_FILE=docker-compose.yaml:compose.ci.yaml:compose.digest.yaml', f'CORE_IMAGE={image}'],
        )
        services = yaml.safe_load((self.root / 'compose.digest.yaml').read_text())['services']
        self.assertEqual(
            services, {name: {'image': image} for name in ('langbot', 'langbot_box', 'langbot_plugin_runtime')}
        )

    def test_reject_missing_stale_or_malformed_reference(self):
        self.assertNotEqual(self.execute(self.pin).returncode, 0)
        for entry in ('', f'{"c" * 40} {DIGEST}', f'{SHA} master', f'{SHA} {DIGEST[:-1]}', f'{SHA} {DIGEST}\nextra'):
            with self.subTest(reference=entry):
                self.reference.write_text(entry)
                self.assertNotEqual(self.execute(self.pin).returncode, 0)
                self.assertFalse(self.envfile.exists())
                self.assertFalse((self.root / 'compose.digest.yaml').exists())
