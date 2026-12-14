"""Self-tests for the static dependency graph and operation boundaries."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest


SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parents[1]
GATE = SCRIPTS_DIR / 'check_module_graph.py'
GRAPH_FILE = SCRIPTS_DIR / 'module_graph.json'


def _operation_name_branches(tree):
    identifiers = {'action', 'operation_id'}

    def identifier(expr):
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == 'getattr':
            return (
                len(expr.args) >= 2
                and isinstance(expr.args[1], ast.Constant)
                and expr.args[1].value in {'action', 'operation_id'}
            )
        return (isinstance(expr, ast.Name) and expr.id in identifiers) or (
            isinstance(expr, ast.Attribute) and expr.attr in {'action', 'operation_id'}
        )

    def fixed(expr):
        if isinstance(expr, ast.Constant):
            return isinstance(expr.value, str)
        if isinstance(expr, ast.Name):
            return expr.id.isupper()
        if isinstance(expr, ast.Attribute):
            return expr.attr.isupper() or (expr.attr == 'value' and fixed(expr.value))
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            return expr.func.id in {'set', 'frozenset'} and len(expr.args) == 1 and fixed(expr.args[0])
        return isinstance(expr, (ast.Set, ast.Tuple, ast.List, ast.Dict))

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and identifier(node.value):
            identifiers.update(target.id for target in node.targets if isinstance(target, ast.Name))
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            left = node.left
            for right in node.comparators:
                if (identifier(left) and fixed(right)) or (identifier(right) and fixed(left)):
                    yield node
                    break
                left = right
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {'startswith', 'endswith'} and identifier(node.func.value):
                yield node
        elif isinstance(node, ast.Match) and identifier(node.subject):
            yield node


class HeartbeatBoundaryTests(unittest.TestCase):
    def test_heartbeat_receives_no_application(self):
        path = REPO_ROOT / 'src/langbot/pkg/telemetry/heartbeat.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.arg):
                self.assertNotIn(node.arg, {'ap', 'app', 'application'}, f'{path}:{node.lineno}')
            elif isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, {'ap', 'app', 'application', 'Application'}, f'{path}:{node.lineno}')
            elif isinstance(node, ast.Name):
                self.assertNotEqual(node.id, 'Application', f'{path}:{node.lineno}')


class OperationDispatchTests(unittest.TestCase):
    def test_generic_execution_uses_operation_metadata(self):
        root = REPO_ROOT / 'src/langbot/pkg/api/application'
        branches = []
        for filename, name in [('api.py', 'ApplicationAPI'), ('execution.py', 'ExecutionAPI')]:
            tree = ast.parse((root / filename).read_text(encoding='utf-8'))
            api = next(cls for cls in tree.body if isinstance(cls, ast.ClassDef) and cls.name == name)
            for method in api.body:
                if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if method.name == '__init__':
                    continue
                for node in _operation_name_branches(method):
                    branches.append(f'{filename}:{node.lineno} {name}.{method.name}: {ast.unparse(node)}')
        tree = ast.parse((root / 'service_operations.py').read_text(encoding='utf-8'))
        adapter = next(fn for fn in tree.body if isinstance(fn, ast.FunctionDef) and fn.name == '_operation')
        for node in _operation_name_branches(adapter):
            branches.append(f'service_operations.py:{node.lineno} _operation: {ast.unparse(node)}')
        if branches:
            self.fail('Move operation-name policies into metadata or adapters.\n' + '\n'.join(branches))

    def test_distinguishes_name_policies_from_dispatch_and_authorization(self):
        for expr in (
            "action != 'vector_search'",
            'action not in STORAGE_ACTIONS',
            "operation.action == 'call_tool'",
            "spec.operation_id.startswith(('one.', 'two.'))",
            "spec.operation_id in {'one', 'two'}",
            'Actions.EXPORT.value == operation.action',
            "getattr(operation, 'action') in ACTIONS",
            'name = operation.action\nif name in ACTIONS: pass',
        ):
            self.assertTrue(list(_operation_name_branches(ast.parse(expr))), expr)
        for expr in (
            'handler.actions[operation.action]',
            'operation.action not in handler.actions',
            'spec.operation_id not in context.allowed_operation_ids',
            "capability not in grants['capabilities']",
            "operation.scope == 'run'",
        ):
            self.assertFalse(list(_operation_name_branches(ast.parse(expr))), expr)


class ModuleGraphGateTests(unittest.TestCase):
    def _write_graph(self, root: Path, modules: dict) -> Path:
        graph_path = root / 'graph.json'
        graph_path.write_text(
            json.dumps(
                {
                    'schema_version': 1,
                    'layers': ['foundation', 'infrastructure', 'domain'],
                    'modules': modules,
                }
            ),
            encoding='utf-8',
        )
        return graph_path

    def _run(self, root: Path, graph_path: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(GATE), '--root', str(root), '--graph', str(graph_path), *extra],
            capture_output=True,
            text=True,
        )

    def test_service_boundaries_apply_without_imports_and_follow_file_scope(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / 'src/langbot/pkg/metrics'
            pkg.mkdir(parents=True)
            graph = self._write_graph(
                root,
                {
                    'metrics': {
                        'layer': 'infrastructure',
                        'application_service_access': {'sender.py': ['user_service']},
                    },
                },
            )
            (pkg / 'sender.py').write_text('getattr(self.ap, "user_service", None)')
            sample = pkg / 'heartbeat.py'
            sample.write_text('source.snapshots()\ncounts.get("email_service")\nsettings["email_service"]')
            ok = self._run(root, graph)
            self.assertEqual(ok.returncode, 0, ok.stdout)
            sample.write_text(
                dedent("""\
                alias = self.ap
                alias.workspace_service.list_active_execution_bindings()
                getattr(alias, 'user_service', None)
                alias.plugin_connector.installation_count(ws)
                self.ap.__dict__['skill_mgr']
                vars(alias).get('alert_service')
            """)
            )
            blocked = self._run(root, graph)
            self.assertEqual(blocked.returncode, 1, blocked.stdout)
            self.assertEqual(blocked.stdout.count('IMPLICIT_SERVICE_DEPENDENCY'), 5, blocked.stdout)

    def test_blocks_undeclared_edges_and_allows_type_checking_imports(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mod in ('config', 'persistence', 'pipeline'):
                (root / f'src/langbot/pkg/{mod}').mkdir(parents=True)
            graph = self._write_graph(
                root,
                {
                    'config': {'layer': 'foundation', 'depends_on': []},
                    'persistence': {'layer': 'infrastructure', 'depends_on': ['config']},
                    'pipeline': {'layer': 'domain', 'depends_on': ['persistence']},
                },
            )
            # TYPE_CHECKING-only upward import is permitted.
            (root / 'src/langbot/pkg/config/sample.py').write_text(
                dedent("""\
                    import typing
                    if typing.TYPE_CHECKING:
                        from ..pipeline import runner
                """),
                encoding='utf-8',
            )
            self.assertEqual(self._run(root, graph).returncode, 0)

            # Runtime import violating depends_on must fail with guidance.
            (root / 'src/langbot/pkg/config/sample.py').write_text(
                'from ..pipeline import runner\n',
                encoding='utf-8',
            )
            bad = self._run(root, graph)
            self.assertEqual(bad.returncode, 1)
            self.assertIn('FORBIDDEN_MODULE_EDGE', bad.stdout)
            self.assertIn('langbot.pkg.config', bad.stdout)
            self.assertIn('langbot.pkg.pipeline', bad.stdout)

    def test_checks_literal_importlib_calls_with_the_same_edge_rules(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / 'src/langbot/pkg'
            for mod in ('box', 'platform'):
                (pkg / mod).mkdir(parents=True)
            graph = self._write_graph(
                root,
                {
                    'box': {'layer': 'infrastructure', 'depends_on': [], 'private_submodules': ['internal']},
                    'platform': {'layer': 'domain', 'depends_on': ['box']},
                },
            )
            (pkg / 'platform/good.py').write_text(
                "from importlib import import_module as load\nload(name='langbot.pkg.box.service')\n",
                encoding='utf-8',
            )
            (pkg / 'box/good.py').write_text(
                dedent("""\
                    import importlib
                    import typing
                    if typing.TYPE_CHECKING:
                        importlib.import_module('langbot.pkg.platform.delivery')
                    importlib.import_module(configured_module)
                    registry.import_module('langbot.pkg.platform.delivery')
                """),
                encoding='utf-8',
            )
            good = self._run(root, graph, '--strict')
            self.assertEqual(good.returncode, 0, (good.stdout, good.stderr))

            (pkg / 'box/bad.py').write_text(
                dedent("""\
                    import importlib
                    import importlib as lib
                    importlib.import_module('langbot.pkg.platform.delivery')
                    lib.import_module('..platform.delivery', __package__)
                    def load():
                        from importlib import import_module
                        return import_module('langbot.pkg.platform.delivery')
                    __import__('langbot.pkg.platform.delivery')
                """),
                encoding='utf-8',
            )
            (pkg / 'platform/bad.py').write_text(
                "from importlib import import_module as load\nload('.internal', package='langbot.pkg.box')\n",
                encoding='utf-8',
            )
            bad = self._run(root, graph)
            self.assertEqual(bad.returncode, 1)
            for line in (3, 4, 7, 8):
                self.assertIn(f'box/bad.py:{line}: FORBIDDEN_MODULE_EDGE', bad.stdout)
            self.assertIn('platform/bad.py:2: PRIVATE_SUBMODULE_IMPORT', bad.stdout)

    def test_enforces_private_submodules_hide_internals(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mod in ('persistence', 'pipeline'):
                (root / f'src/langbot/pkg/{mod}').mkdir(parents=True)
            graph = self._write_graph(
                root,
                {
                    'persistence': {
                        'layer': 'infrastructure',
                        'depends_on': [],
                        'private_submodules': ['databases', 'migrations'],
                    },
                    'pipeline': {'layer': 'domain', 'depends_on': ['persistence']},
                },
            )
            # Public persistence import is allowed.
            (root / 'src/langbot/pkg/pipeline/good.py').write_text(
                'from langbot.pkg.persistence import tenant_uow\n',
                encoding='utf-8',
            )
            self.assertEqual(self._run(root, graph).returncode, 0)

            # Importing a private submodule fails even though persistence is in depends_on.
            (root / 'src/langbot/pkg/pipeline/bad.py').write_text(
                'from ..persistence.databases import sqlite\n',
                encoding='utf-8',
            )
            bad = self._run(root, graph)
            self.assertEqual(bad.returncode, 1)
            self.assertIn('PRIVATE_SUBMODULE_IMPORT', bad.stdout)
            self.assertIn('langbot.pkg.persistence.databases', bad.stdout)

    def test_rejects_unregistered_new_package_and_supports_strict_and_mermaid(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mod in ('config', 'unregistered_pkg'):
                (root / f'src/langbot/pkg/{mod}').mkdir(parents=True)
            graph = self._write_graph(
                root,
                {'config': {'layer': 'foundation', 'depends_on': []}},
            )
            bad = self._run(root, graph)
            self.assertEqual(bad.returncode, 1)
            self.assertIn('UNREGISTERED_MODULE', bad.stdout)

            # Mermaid output renders cleanly.
            mermaid = self._run(root, graph, '--mermaid')
            self.assertEqual(mermaid.returncode, 0)
            self.assertIn('flowchart LR', mermaid.stdout)

    def test_splits_upward_debt_into_shrink_only_legacy_upward_depends_on(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mod in ('config', 'persistence', 'pipeline'):
                (root / f'src/langbot/pkg/{mod}').mkdir(parents=True)

            # Upward dependency declared in depends_on must be rejected.
            bad_upward = self._write_graph(
                root,
                {
                    'config': {'layer': 'foundation', 'depends_on': ['pipeline']},
                    'persistence': {'layer': 'infrastructure', 'depends_on': ['config']},
                    'pipeline': {'layer': 'domain', 'depends_on': ['persistence']},
                },
            )
            res = self._run(root, bad_upward)
            self.assertEqual(res.returncode, 1)
            self.assertIn('UPWARD_DEPENDENCY_IN_DEPENDS_ON', res.stdout)

            # Non-upward dependency declared in legacy_upward_depends_on must be rejected.
            bad_legacy = self._write_graph(
                root,
                {
                    'config': {'layer': 'foundation', 'depends_on': []},
                    'persistence': {
                        'layer': 'infrastructure',
                        'depends_on': [],
                        'legacy_upward_depends_on': ['config'],
                        'legacy_upward_readiness': {
                            'config': {
                                'coverage_tier': 'partial',
                                'mutation_status': 'not_run',
                                'refactor_admitted': False,
                                'tests': [],
                                'notes': 'test fixture',
                            }
                        },
                    },
                    'pipeline': {'layer': 'domain', 'depends_on': ['persistence']},
                },
            )
            res = self._run(root, bad_legacy)
            self.assertEqual(res.returncode, 1)
            self.assertIn('INVALID_LEGACY_UPWARD_EDGE', res.stdout)

            # Active legacy upward edge is allowed while imported, and rendered dashed in Mermaid.
            ratchet_graph = self._write_graph(
                root,
                {
                    'config': {
                        'layer': 'foundation',
                        'depends_on': [],
                        'legacy_upward_depends_on': ['pipeline'],
                        'legacy_upward_readiness': {
                            'pipeline': {
                                'coverage_tier': 'partial',
                                'mutation_status': 'not_run',
                                'refactor_admitted': False,
                                'tests': [],
                                'notes': 'test fixture',
                            }
                        },
                    },
                    'persistence': {'layer': 'infrastructure', 'depends_on': ['config']},
                    'pipeline': {'layer': 'domain', 'depends_on': ['persistence']},
                },
            )
            sample = root / 'src/langbot/pkg/config/sample.py'
            sample.write_text('from ..pipeline import runner\n', encoding='utf-8')
            self.assertEqual(self._run(root, ratchet_graph).returncode, 0)

            mermaid = self._run(root, ratchet_graph, '--mermaid')
            self.assertEqual(mermaid.returncode, 0)
            self.assertIn('config -.-> pipeline', mermaid.stdout)

            # Once the runtime import is removed, the gate fails so legacy_upward_depends_on shrinks.
            sample.write_text(
                'import typing\nif typing.TYPE_CHECKING:\n    from ..pipeline import runner\n',
                encoding='utf-8',
            )
            stale = self._run(root, ratchet_graph)
            self.assertEqual(stale.returncode, 1)
            self.assertIn('STALE_LEGACY_UPWARD_EDGE', stale.stdout)
            self.assertIn('config -> pipeline', stale.stdout)

    def test_enforces_legacy_upward_readiness_schema_and_hard_invariants(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mod in ('config', 'pipeline'):
                (root / f'src/langbot/pkg/{mod}').mkdir(parents=True)
            (root / 'src/langbot/pkg/config/sample.py').write_text('from ..pipeline import runner\n', encoding='utf-8')

            # Missing legacy_upward_readiness fails closed.
            missing_graph = self._write_graph(
                root,
                {
                    'config': {'layer': 'foundation', 'depends_on': [], 'legacy_upward_depends_on': ['pipeline']},
                    'pipeline': {'layer': 'domain', 'depends_on': ['config']},
                },
            )
            missing_res = self._run(root, missing_graph)
            self.assertEqual(missing_res.returncode, 1)
            self.assertIn('MISSING_LEGACY_UPWARD_READINESS', missing_res.stdout)

            # Orphan readiness entry fails closed.
            orphan_graph = self._write_graph(
                root,
                {
                    'config': {
                        'layer': 'foundation',
                        'depends_on': [],
                        'legacy_upward_depends_on': ['pipeline'],
                        'legacy_upward_readiness': {
                            'pipeline': {
                                'coverage_tier': 'partial',
                                'mutation_status': 'not_run',
                                'refactor_admitted': False,
                                'tests': [],
                                'notes': 'ok',
                            },
                            'ghost': {
                                'coverage_tier': 'none',
                                'mutation_status': 'not_run',
                                'refactor_admitted': False,
                                'tests': [],
                                'notes': 'orphan',
                            },
                        },
                    },
                    'pipeline': {'layer': 'domain', 'depends_on': ['config']},
                },
            )
            orphan_res = self._run(root, orphan_graph)
            self.assertEqual(orphan_res.returncode, 1)
            self.assertIn('ORPHAN_LEGACY_UPWARD_READINESS', orphan_res.stdout)

            # Invalid coverage_tier and mutation_status fail closed.
            bad_enum_graph = self._write_graph(
                root,
                {
                    'config': {
                        'layer': 'foundation',
                        'depends_on': [],
                        'legacy_upward_depends_on': ['pipeline'],
                        'legacy_upward_readiness': {
                            'pipeline': {
                                'coverage_tier': 'full',
                                'mutation_status': 'done',
                                'refactor_admitted': False,
                                'tests': [],
                                'notes': 'bad enums',
                            },
                        },
                    },
                    'pipeline': {'layer': 'domain', 'depends_on': ['config']},
                },
            )
            bad_enum_res = self._run(root, bad_enum_graph)
            self.assertEqual(bad_enum_res.returncode, 1)
            self.assertIn('INVALID_LEGACY_UPWARD_READINESS', bad_enum_res.stdout)
            self.assertIn('coverage_tier', bad_enum_res.stdout)
            self.assertIn('mutation_status', bad_enum_res.stdout)

            # Hard invariant: refactor_admitted=true requires sufficient + verified.
            invalid_admissions = [
                ('sufficient', 'not_run'),
                ('sufficient', 'pending_gaps'),
                ('partial', 'verified'),
                ('none', 'verified'),
            ]
            for tier, status in invalid_admissions:
                bad_admit = self._write_graph(
                    root,
                    {
                        'config': {
                            'layer': 'foundation',
                            'depends_on': [],
                            'legacy_upward_depends_on': ['pipeline'],
                            'legacy_upward_readiness': {
                                'pipeline': {
                                    'coverage_tier': tier,
                                    'mutation_status': status,
                                    'refactor_admitted': True,
                                    'tests': [],
                                    'notes': 'illegal admission',
                                },
                            },
                        },
                        'pipeline': {'layer': 'domain', 'depends_on': ['config']},
                    },
                )
                res = self._run(root, bad_admit)
                self.assertEqual(res.returncode, 1, (tier, status, res.stdout, res.stderr))
                self.assertIn('INVALID_REFACTOR_ADMISSION', res.stdout)

            # Valid admission: sufficient + verified + refactor_admitted=true passes.
            valid_admit = self._write_graph(
                root,
                {
                    'config': {
                        'layer': 'foundation',
                        'depends_on': [],
                        'legacy_upward_depends_on': ['pipeline'],
                        'legacy_upward_readiness': {
                            'pipeline': {
                                'coverage_tier': 'sufficient',
                                'mutation_status': 'verified',
                                'refactor_admitted': True,
                                'tests': ['tests/unit_tests/test_sample.py'],
                                'notes': 'mutation verified',
                            },
                        },
                    },
                    'pipeline': {'layer': 'domain', 'depends_on': ['config']},
                },
            )
            ok = self._run(root, valid_admit)
            self.assertEqual(ok.returncode, 0, (ok.stdout, ok.stderr))

    def test_refactor_admission_blocks_unadmitted_edge_and_allows_admitted_edge(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_path = root / 'base_graph.json'
            target_path = root / 'target_graph.json'

            base_payload = {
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
                                'tests': ['tests/unit_tests/test_sample.py'],
                                'notes': 'admitted',
                            },
                            'pipeline': {
                                'coverage_tier': 'partial',
                                'mutation_status': 'not_run',
                                'refactor_admitted': False,
                                'tests': [],
                                'notes': 'not admitted',
                            },
                        },
                    },
                    'persistence': {'layer': 'infrastructure', 'depends_on': ['config']},
                    'pipeline': {'layer': 'domain', 'depends_on': ['persistence']},
                },
            }
            base_path.write_text(json.dumps(base_payload), encoding='utf-8')

            # Removing admitted edge (`config -> persistence`) is allowed.
            admitted_target = json.loads(json.dumps(base_payload))
            admitted_target['modules']['config']['legacy_upward_depends_on'] = ['pipeline']
            del admitted_target['modules']['config']['legacy_upward_readiness']['persistence']
            target_path.write_text(json.dumps(admitted_target), encoding='utf-8')
            ok = self._run(root, target_path, '--check-refactor-admission', str(base_path))
            self.assertEqual(ok.returncode, 0, (ok.stdout, ok.stderr))

            # Removing unadmitted edge (`config -> pipeline`) must fail with UNADMITTED_REFACTOR.
            unadmitted_target = json.loads(json.dumps(base_payload))
            unadmitted_target['modules']['config']['legacy_upward_depends_on'] = ['persistence']
            del unadmitted_target['modules']['config']['legacy_upward_readiness']['pipeline']
            target_path.write_text(json.dumps(unadmitted_target), encoding='utf-8')
            blocked = self._run(root, target_path, '--check-refactor-admission', str(base_path))
            self.assertEqual(blocked.returncode, 1, (blocked.stdout, blocked.stderr))
            self.assertIn('UNADMITTED_REFACTOR', blocked.stdout)
            self.assertIn('config -> pipeline', blocked.stdout)

    def test_repo_module_graph_passes_and_readiness_tests_exist(self):
        res = self._run(REPO_ROOT, GRAPH_FILE)
        self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))

        graph = json.loads(GRAPH_FILE.read_text(encoding='utf-8'))
        for mod, spec in graph['modules'].items():
            legacy = spec.get('legacy_upward_depends_on', [])
            readiness = spec.get('legacy_upward_readiness', {})
            self.assertEqual(set(legacy), set(readiness.keys()), mod)
            for dep in legacy:
                entry = readiness[dep]
                if entry['refactor_admitted']:
                    self.assertEqual(entry['coverage_tier'], 'sufficient', (mod, dep))
                    self.assertEqual(entry['mutation_status'], 'verified', (mod, dep))
                for test_path in entry['tests']:
                    self.assertTrue((REPO_ROOT / test_path).is_file(), (mod, dep, test_path))


if __name__ == '__main__':
    unittest.main(verbosity=2)
