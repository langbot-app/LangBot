"""Self-tests for the unified refactor readiness and admission gate."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parents[1]
GATE = SCRIPTS_DIR / 'check_refactor_readiness.py'


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ['git', '-C', str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    )


class RefactorReadinessGateTests(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(GATE), *args],
            capture_output=True,
            text=True,
        )

    def _init_repo_with_base(self, root: Path) -> None:
        _git(root, 'init')
        _git(root, 'config', 'user.email', 'test@example.com')
        _git(root, 'config', 'user.name', 'Test User')
        scripts_dir = root / 'scripts/gates'
        scripts_dir.mkdir(parents=True, exist_ok=True)

        graph = {
            'schema_version': 1,
            'layers': ['foundation', 'infrastructure', 'domain'],
            'modules': {
                'config': {
                    'layer': 'foundation',
                    'depends_on': [],
                    'legacy_upward_depends_on': ['persistence', 'pipeline'],
                    'legacy_upward_readiness': {
                        'persistence': {
                            'coverage_tier': 'sufficient',
                            'mutation_status': 'verified',
                            'refactor_admitted': True,
                            'tests': ['tests/unit_tests/test_persistence.py'],
                            'notes': 'admitted edge',
                        },
                        'pipeline': {
                            'coverage_tier': 'partial',
                            'mutation_status': 'not_run',
                            'refactor_admitted': False,
                            'tests': [],
                            'notes': 'unadmitted edge',
                        },
                    },
                },
                'persistence': {'layer': 'infrastructure', 'depends_on': ['config']},
                'pipeline': {'layer': 'domain', 'depends_on': ['persistence']},
            },
        }
        baseline = {
            'src/langbot/pkg/box/a.py': {'DIALECT_NAME_BRANCH': 1},
            'src/langbot/pkg/box/b.py': {'STORAGE_DIALECT_IMPORT': 2},
        }
        readiness = {
            'src/langbot/pkg/box/a.py': {
                'DIALECT_NAME_BRANCH': {
                    'id': 'S01',
                    'count': 1,
                    'coverage_tier': 'none',
                    'mutation_status': 'not_run',
                    'refactor_admitted': False,
                    'tests': [],
                    'notes': 'unadmitted single item',
                }
            },
            'src/langbot/pkg/box/b.py': {
                'STORAGE_DIALECT_IMPORT': {
                    'id': 'S02,S03',
                    'count': 2,
                    'coverage_tier': 'partial',
                    'mutation_status': 'not_run',
                    'refactor_admitted': False,
                    'tests': ['tests/unit_tests/test_b.py'],
                    'notes': 'mixed items',
                    'items': [
                        {
                            'id': 'S02',
                            'coverage_tier': 'partial',
                            'mutation_status': 'not_run',
                            'refactor_admitted': False,
                            'tests': [],
                            'notes': 'unadmitted',
                        },
                        {
                            'id': 'S03',
                            'coverage_tier': 'sufficient',
                            'mutation_status': 'verified',
                            'refactor_admitted': True,
                            'tests': ['tests/unit_tests/test_b.py'],
                            'notes': 'admitted',
                        },
                    ],
                }
            },
        }
        (scripts_dir / 'module_graph.json').write_text(json.dumps(graph, indent=2) + '\n', encoding='utf-8')
        (scripts_dir / 'storage_boundaries_baseline.json').write_text(
            json.dumps(baseline, indent=2) + '\n', encoding='utf-8'
        )
        (scripts_dir / 'storage_boundaries_readiness.json').write_text(
            json.dumps(readiness, indent=2) + '\n', encoding='utf-8'
        )
        _git(root, 'add', '.')
        _git(root, 'commit', '-m', 'base')

    def test_repo_summary_json_succeeds_and_matches_inventories(self):
        res = self._run('--summary', '--json')
        self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
        data = json.loads(res.stdout)
        self.assertTrue(data['ok'])
        self.assertEqual(data['errors'], [])
        self.assertGreater(data['module_graph']['total'], 0)
        self.assertGreater(data['storage_boundaries']['total'], 0)

    def test_git_base_ref_allows_admitted_removals_and_blocks_unadmitted_ones(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._init_repo_with_base(root)
            scripts_dir = root / 'scripts/gates'
            graph_file = scripts_dir / 'module_graph.json'
            baseline_file = scripts_dir / 'storage_boundaries_baseline.json'
            readiness_file = scripts_dir / 'storage_boundaries_readiness.json'

            common_args = [
                '--root',
                str(root),
                '--base-ref',
                'HEAD',
                '--target-graph',
                str(graph_file),
                '--target-storage-baseline',
                str(baseline_file),
                '--target-storage-readiness',
                str(readiness_file),
                '--json',
            ]

            # Unchanged working tree passes.
            same = self._run(*common_args)
            self.assertEqual(same.returncode, 0, (same.stdout, same.stderr))
            self.assertTrue(json.loads(same.stdout)['ok'])

            # Removing admitted edge (`config -> persistence`) and admitted storage item (`S03`) passes.
            graph = json.loads(graph_file.read_text(encoding='utf-8'))
            graph['modules']['config']['legacy_upward_depends_on'] = ['pipeline']
            del graph['modules']['config']['legacy_upward_readiness']['persistence']
            graph_file.write_text(json.dumps(graph, indent=2) + '\n', encoding='utf-8')

            baseline = json.loads(baseline_file.read_text(encoding='utf-8'))
            baseline['src/langbot/pkg/box/b.py']['STORAGE_DIALECT_IMPORT'] = 1
            baseline_file.write_text(json.dumps(baseline, indent=2) + '\n', encoding='utf-8')

            readiness = json.loads(readiness_file.read_text(encoding='utf-8'))
            readiness['src/langbot/pkg/box/b.py']['STORAGE_DIALECT_IMPORT'] = {
                'id': 'S02',
                'count': 1,
                'coverage_tier': 'partial',
                'mutation_status': 'not_run',
                'refactor_admitted': False,
                'tests': [],
                'notes': 'remaining item',
            }
            readiness_file.write_text(json.dumps(readiness, indent=2) + '\n', encoding='utf-8')

            admitted = self._run(*common_args)
            self.assertEqual(admitted.returncode, 0, (admitted.stdout, admitted.stderr))
            self.assertTrue(json.loads(admitted.stdout)['ok'])

            # Also removing unadmitted edge (`config -> pipeline`) and unadmitted storage item (`S01`) fails both.
            graph['modules']['config']['legacy_upward_depends_on'] = []
            graph['modules']['config']['legacy_upward_readiness'] = {}
            graph_file.write_text(json.dumps(graph, indent=2) + '\n', encoding='utf-8')

            del baseline['src/langbot/pkg/box/a.py']
            baseline_file.write_text(json.dumps(baseline, indent=2) + '\n', encoding='utf-8')
            del readiness['src/langbot/pkg/box/a.py']
            readiness_file.write_text(json.dumps(readiness, indent=2) + '\n', encoding='utf-8')

            blocked = self._run(*common_args)
            self.assertEqual(blocked.returncode, 1, (blocked.stdout, blocked.stderr))
            payload = json.loads(blocked.stdout)
            self.assertFalse(payload['ok'])
            self.assertTrue(any('config -> pipeline' in err for err in payload['module_graph_errors']), payload)
            self.assertTrue(any('S01' in err for err in payload['storage_boundary_errors']), payload)

    def test_missing_base_ref_fails_closed(self):
        res = self._run('--base-ref', 'refs/heads/does-not-exist-never')
        self.assertEqual(res.returncode, 2, (res.stdout, res.stderr))
        self.assertIn('ERROR:', res.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
