"""Exercise the change selector against real Git commits and CI evidence policies."""

import ast
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

from tools.verify_junit import verify_report


ROOT = Path(__file__).resolve().parents[2]
CLASSIFIER = ROOT / '.github/actions/classify-test-changes/classify.py'


class ChangeSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'repo'
        self.root.mkdir()
        self.output = self.root.parent / 'outputs'
        self.git('init', '-q')
        self.git('config', 'user.name', 'CI')
        self.git('config', 'user.email', 'ci@example.invalid')
        self.git('commit', '--allow-empty', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD').strip()

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.root, text=True)

    def write(self, path):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('test\n')

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-qm', 'change')

    def run_selector(self, event='pull_request', base=None, pr_head=''):
        self.output.unlink(missing_ok=True)
        subprocess.run(
            [sys.executable, str(CLASSIFIER)],
            cwd=self.root,
            env={
                **os.environ,
                'EVENT_NAME': event,
                'BASE_SHA': self.base if base is None else base,
                'PR_HEAD_SHA': pr_head,
                'GITHUB_OUTPUT': str(self.output),
                'GITHUB_STEP_SUMMARY': '',
            },
            check=True,
        )
        outputs = dict(line.split('=', 1) for line in self.output.read_text().splitlines())
        paths = json.loads(outputs.pop('changed_paths'))
        self.smoke = outputs.pop('smoke') == 'true'
        return {name for name, value in outputs.items() if value == 'true'}, paths

    def test_representative_changes_select_and_omit_expected_boundaries(self):
        cases = [
            ('src/langbot/pkg/render/service.py', {'core', 'permissions', 'plugin_identity'}, {'frontend'}),
            ('renderer/Dockerfile', {'core', 'permissions', 'plugin_identity'}, {'frontend'}),
            ('src/langbot/pkg/command/runner_sessions.py', {'core', 'sdk', 'plugins', 'plugin_identity'}, {'frontend'}),
            (
                'tests/e2e/utils/public_file_runner.py',
                {'core', 'sdk', 'permissions', 'persistence', 'plugins', 'plugin_identity'},
                {'seekdb'},
            ),
            (
                'src/langbot/pkg/agent/runner/session_controls.py',
                {'core', 'sdk', 'plugins', 'plugin_identity'},
                {'frontend'},
            ),
            ('docs/en/dev.mdx', {'docs'}, {'core', 'frontend', 'sdk', 'packaging', 'persistence'}),
            ('web/src/components/widget.tsx', {'frontend'}, {'core', 'sdk', 'persistence', 'packaging'}),
            ('tests/daily/browser_models.py', {'frontend', 'core'}, {'sdk', 'box'}),
            ('tests/daily/browser_cases.json', {'frontend', 'core'}, {'sdk', 'box'}),
            ('tools/capabilities/browser_coverage.py', {'frontend', 'core'}, {'sdk', 'box'}),
            ('tests/daily/test_browser_journeys.py', {'frontend', 'core'}, {'sdk', 'box'}),
            ('src/langbot/pkg/provider/modelmgr/requester.py', {'frontend', 'core'}, {'sdk', 'box'}),
            ('plugins/KnowledgeEngine/LangRAG/main.py', {'frontend', 'plugins'}, {'core', 'sdk'}),
            ('src/langbot/pkg/command/processor.py', {'core', 'plugin_identity', 'plugins'}, {'core_full', 'frontend'}),
            ('src/langbot/pkg/i18n/messages.py', {'core'}, {'core_full', 'frontend', 'sdk', 'persistence'}),
            (
                'sdk/src/langbot_plugin/runtime/file.py',
                {'sdk', 'compatibility', 'box', 'core_full', 'plugins'},
                {'docs'},
            ),
            (
                'src/langbot/pkg/persistence/alembic/versions/new.py',
                {'permissions', 'persistence', 'core'},
                {'compatibility', 'frontend'},
            ),
            (
                '.github/workflows/run-tests.yml',
                {
                    'workflows',
                    'core_full',
                    'compatibility',
                    'persistence',
                    'permissions',
                    'frontend',
                    'docs',
                    'box',
                    'packaging',
                },
                set(),
            ),
            ('uv.lock', {'core_full', 'compatibility', 'persistence', 'frontend', 'box', 'packaging'}, {'docs'}),
            ('src/langbot/pkg/api/application/operation.py', {'sdk', 'permissions', 'compiled_cli'}, {'packaging'}),
            ('src/langbot/pkg/vector/seekdb.py', {'core', 'seekdb'}, {'box', 'packaging'}),
        ]
        for path, expected, excluded in cases:
            with self.subTest(path=path):
                self.git('reset', '--hard', self.base)
                self.write(path)
                self.commit()
                lanes, changed = self.run_selector()
                self.assertEqual(changed, [path])
                self.assertTrue(expected <= lanes, expected - lanes)
                self.assertFalse(excluded & lanes, excluded & lanes)

    def test_platform_and_runner_regressions_follow_individual_product_changes(self):
        from fnmatch import fnmatchcase

        import yaml

        from tools.ci_core_tests import select_core_tests

        for source, test in (
            ('src/langbot/pkg/platform/sources/line.py', 'test_line_eba_adapter.py'),
            ('src/langbot/pkg/platform/adapters/line/adapter.py', 'test_line_eba_adapter.py'),
            ('src/langbot/pkg/platform/sources/telegram.py', 'test_telegram_eba_adapter.py'),
            ('src/langbot/pkg/platform/adapters/telegram/interaction.py', 'test_telegram_eba_adapter.py'),
            ('src/langbot/libs/openclaw_weixin_api/client.py', 'test_openclaw_weixin_client.py'),
        ):
            with self.subTest(source=source):
                self.git('reset', '--hard', self.base)
                self.write(source)
                self.commit()
                lanes, paths = self.run_selector()
                self.assertIn('core', lanes)
                unit, _ = select_core_tests(paths, 'core_full' in lanes, ROOT)
                self.assertTrue(any(Path('tests/unit_tests/platform', test).is_relative_to(p) for p in unit))
        workflow = yaml.safe_load((ROOT / '.github/workflows/plugins-runner-tests.yml').read_text())
        filters = workflow[True]['pull_request']['paths']
        for runner in ('dify', 'n8n', 'multica'):
            path = f'plugins/Runner/{runner}-agent/components/runner/default.py'
            matches = [p for p in filters if fnmatchcase(path, p.removeprefix('!'))]
            self.assertTrue(matches and not matches[-1].startswith('!'), path)

    def test_large_diff_keeps_tail_and_checks_both_sides_of_rename(self):
        original = 'src/langbot/pkg/persistence/old.py'
        self.write(original)
        self.commit()
        self.base = self.git('rev-parse', 'HEAD').strip()
        docs = {f'docs/en/{index:03d}.md' for index in range(320)}
        for path in sorted(docs):
            self.write(path)
        self.git('mv', original, 'docs/en/renamed.md')
        self.commit()
        lanes, changed = self.run_selector()
        self.assertCountEqual(changed, docs | {original, 'docs/en/renamed.md'})
        self.assertEqual(lanes, {'core', 'docs', 'permissions', 'persistence'})

    def test_production_images_only_follow_image_inputs(self):
        for path, expected in (
            ('plugins/Runner/README.md', False),
            ('plugins/Runner/LocalAgent/pkg/context_pipeline.py', False),
            ('tools/README.md', False),
            ('tools/runners/regression_traffic.py', False),
            ('.github/workflows/run-tests.yml', False),
            ('src/langbot/pkg/platform/sources/matrix.py', False),
            ('Dockerfile', True),
            ('.dockerignore', True),
            ('uv.lock', True),
            ('sdk/src/langbot_plugin/box/client.py', True),
            ('packaging/entrypoint.sh', True),
            ('.github/workflows/core-packaging.yml', True),
            ('.github/actions/classify-test-changes/classify.py', True),
            ('web/pnpm-lock.yaml', True),
        ):
            with self.subTest(path=path):
                self.git('reset', '--hard', self.base)
                self.write(path)
                self.commit()
                lanes, changed = self.run_selector()
                self.assertEqual(changed, [path])
                self.assertEqual('production_image' in lanes, expected)
                if path.startswith(('plugins/', 'tools/')):
                    self.assertIn('packaging', lanes)

    def test_untested_assets_and_standalone_workflows_do_not_select_test_lanes(self):
        cases = [
            ('res/langbot-desktop.png', set()),
            ('res/announcement.json', set()),
            ('desktop/src-tauri/tauri.conf.json', set()),
            ('skills/skills/langbot-dev/SKILL.md', set()),
            ('skills/scripts/e2e/login.mjs', set()),
            ('examples/http-bot/server.py', set()),
            ('examples/plugin-page-ui/index.html', {'frontend'}),
            ('.mcp.json', set()),
            ('.pre-commit-config.yaml', set()),
            ('codecov.yml', set()),
            ('context7.json', set()),
            ('.github/dependabot.yml', set()),
            ('.github/pull_request_template.md', set()),
            ('.gitignore', {'packaging'}),
            ('.github/workflows/cla.yml', {'workflows'}),
            ('.github/workflows/build-desktop.yaml', {'workflows'}),
            ('.github/workflows/publish-to-pypi.yml', {'workflows'}),
        ]
        for path, expected in cases:
            with self.subTest(path=path):
                self.git('reset', '--hard', self.base)
                self.write(path)
                self.commit()
                lanes, changed = self.run_selector()
                self.assertEqual(changed, [path])
                self.assertEqual(lanes, expected)

    def test_untested_assets_do_not_hide_code_changed_in_the_same_pr(self):
        self.write('res/langbot-desktop.png')
        self.write('src/langbot/pkg/persistence/mgr.py')
        self.commit()
        lanes, _ = self.run_selector()
        self.assertTrue({'core', 'persistence', 'permissions'} <= lanes)

    def test_standalone_workflows_exist_and_are_not_reused_or_classified(self):
        namespace = runpy.run_path(str(CLASSIFIER))
        reused = set()
        for workflow in (ROOT / '.github/workflows').iterdir():
            text = workflow.read_text(encoding='utf-8')
            for line in text.splitlines():
                if 'uses: ./.github/workflows/' in line:
                    reused.add(line.split('uses: ./', 1)[1].split()[0])
        for path in sorted(namespace['STANDALONE_WORKFLOWS']):
            with self.subTest(path=path):
                text = (ROOT / path).read_text(encoding='utf-8')
                self.assertNotIn(path, reused)
                self.assertNotIn('workflow_call', text)
                self.assertNotIn('classify-test-changes', text)

    def test_readme_assets_do_not_select_p0_acceptance(self):
        select = runpy.run_path(str(ROOT / 'scripts/build/p0_acceptance_scope.py'))['select']
        self.assertEqual(
            select(['README.md', 'res/langbot-desktop.png']),
            {'image': False, 'permissions': False, 'persistence': False},
        )

    def test_core_smoke_skips_only_pull_requests_that_cannot_affect_it(self):
        cases = [
            (['README.md', 'README_CN.md', 'res/langbot-desktop.png'], False),
            (['docs/en/guide.mdx', 'dev-docs/review/note.md', 'LICENSE'], False),
            (['desktop/src-tauri/tauri.conf.json', 'examples/http-bot/server.py'], False),
            (['skills/skills/langbot-dev/SKILL.md', '.github/pull_request_template.md'], False),
            (['skills/skills/langbot-testing/fixtures/rag/parser-golden.html'], True),
            (['README.md', 'src/langbot/pkg/i18n/messages.py'], True),
            (['web/src/components/widget.tsx'], True),
            (['web/src/app/home/components/entity-basic-info/EntityTitleEditButton.tsx'], False),
            (['web/src/app/home/knowledge/page.tsx', 'src/langbot/pkg/i18n/messages.py'], True),
            (['plugins/Runner/LocalAgent/README.md'], True),
            (['tools/README.md'], True),
            (['.github/workflows/cla.yml'], True),
            (['.gitignore'], True),
            (['newdir/module.py'], True),
        ]
        for paths, expected in cases:
            with self.subTest(paths=paths):
                self.git('reset', '--hard', self.base)
                for path in paths:
                    self.write(path)
                self.commit()
                self.run_selector()
                self.assertEqual(self.smoke, expected)
                self.run_selector('push')
                self.assertTrue(self.smoke)
        self.run_selector(base='f' * 40)
        self.assertTrue(self.smoke)
        for event in ('schedule', 'workflow_dispatch'):
            self.run_selector(event)
            self.assertTrue(self.smoke)

    def test_unknown_locations_still_select_every_lane(self):
        classify = runpy.run_path(str(CLASSIFIER))['classify']
        for path in ('newdir/module.py', 'unknown.toml', '.github/new-config.yml'):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), set(runpy.run_path(str(CLASSIFIER))['LANES']))

    def test_missing_base_fails_open_and_full_entries_do_not_use_event_diff(self):
        missing, paths = self.run_selector(base='f' * 40)
        self.assertEqual(paths, [])
        self.assertIn('compatibility', missing)
        self.assertIn('workflows', missing)
        self.assertEqual(self.run_selector(), (missing, []))
        self.assertTrue(self.smoke)
        self.assertEqual(self.run_selector('schedule')[0], missing)
        self.assertEqual(self.run_selector('workflow_dispatch')[0], missing)

    def test_tools_changes_select_by_actual_consumer(self):
        ci_tool_lanes = {'workflows', 'core_full', 'compatibility', 'packaging'}
        cases = [
            ('tools/base/observations.py', {'core', 'packaging'}, {'compatibility', 'core_full'}),
            ('tools/runners/box_dst.py', {'core', 'box'}, {'core_full'}),
            ('tools/capabilities/box/lifecycle_driver.py', {'core', 'box'}, {'core_full'}),
            ('tools/cases/box/lifecycle_scenarios.py', {'core', 'box'}, {'core_full'}),
            ('tools/tests/test_box_dst.py', {'core', 'box'}, {'core_full'}),
            ('tools/base/deterministic_clock.py', {'core', 'box'}, {'core_full'}),
            ('tools/base/deterministic_scheduler.py', {'core', 'box'}, {'core_full'}),
            ('tests/manual/sqlite_write_admission.py', {'core', 'box'}, {'core_full'}),
            ('scripts/probes/cloud_runtime_soak.py', {'core', 'packaging'}, {'compatibility', 'core_full'}),
            ('scripts/probes/unmapped.py', {'core', 'core_full'}, set()),
            (
                'tools/runners/regression_traffic.py',
                {'core', 'packaging'},
                {'compatibility', 'core_full', 'box', 'docs'},
            ),
            (
                'tools/capabilities/observability_contract.py',
                {'core', 'packaging'},
                {'compatibility', 'core_full', 'box'},
            ),
            ('tools/tests/test_observability_contract.py', {'core', 'packaging'}, {'compatibility', 'core_full'}),
            ('tools/README.md', {'packaging'}, {'core', 'compatibility', 'core_full'}),
            ('tools/base/http_bot.py', {'core', 'box', 'packaging'}, {'compatibility', 'frontend', 'docs'}),
            ('tools/base/service_logs.py', {'core', 'box', 'packaging'}, {'compatibility', 'frontend', 'docs'}),
            (
                'tools/cases/lifecycle.py',
                {'core', 'box', 'packaging'},
                {'compatibility', 'frontend', 'docs'},
            ),
            ('tools/runners/mock_llm.py', {'core', 'box', 'packaging'}, {'compatibility', 'frontend', 'docs'}),
            ('tools/ci_core_tests.py', ci_tool_lanes, {'production_image'}),
            ('tools/ci_startup.py', ci_tool_lanes, {'production_image'}),
            ('tools/ci_core_shards.py', ci_tool_lanes, {'production_image'}),
            ('tools/verify_junit.py', ci_tool_lanes, {'production_image'}),
            ('tools/check_ci_telemetry.py', ci_tool_lanes, {'production_image'}),
            ('tools/tests/test_ci_selection.py', ci_tool_lanes, {'production_image'}),
            ('tools/tests/test_p0_acceptance.py', ci_tool_lanes, {'production_image'}),
            ('tools/new_ci_helper.py', ci_tool_lanes, {'production_image'}),
        ]
        for path, expected, excluded in cases:
            with self.subTest(path=path):
                self.git('reset', '--hard', self.base)
                self.write(path)
                self.commit()
                lanes, changed = self.run_selector()
                self.assertEqual(changed, [path])
                self.assertTrue(expected <= lanes, expected - lanes)
                self.assertFalse(excluded & lanes, excluded & lanes)

    def test_synthetic_pr_merge_ignores_stale_base_commits_on_target_branch(self):
        old_base = self.base
        self.git('checkout', '-qb', 'pr-branch', old_base)
        self.write('docs/en/guide.mdx')
        self.commit()
        pr_head = self.git('rev-parse', 'HEAD').strip()

        self.git('checkout', '-qb', 'target-branch', old_base)
        self.write('uv.lock')
        self.write('sdk/src/langbot_plugin/version.py')
        self.commit()
        self.git('merge', '--no-ff', '-m', 'Merge PR into current target', pr_head)

        lanes, changed = self.run_selector(event='pull_request', base=old_base, pr_head=pr_head)
        self.assertEqual(changed, ['docs/en/guide.mdx'])
        self.assertEqual(lanes, {'docs'})

        # Without a matching PR_HEAD_SHA (e.g. a non-synthetic branch merge),
        # fall back to the full BASE_SHA..HEAD diff rather than narrowing.
        fallback_lanes, fallback_changed = self.run_selector(
            event='pull_request', base=old_base, pr_head=self.git('rev-parse', 'HEAD').strip()
        )
        self.assertIn('uv.lock', fallback_changed)
        self.assertIn('compatibility', fallback_lanes)

        # When the target branch was force-pushed so BASE_SHA is not an ancestor
        # of p1, fall back to BASE_SHA..HEAD rather than narrowing.
        self.git('checkout', '--orphan', 'rewritten-target')
        self.git('rm', '-rfq', '.')
        self.write('pyproject.toml')
        self.commit()
        rewritten_base = self.git('rev-parse', 'HEAD').strip()
        self.git('checkout', '-q', 'target-branch')
        rewritten_lanes, rewritten_changed = self.run_selector(
            event='pull_request', base=rewritten_base, pr_head=pr_head
        )
        self.assertIn('pyproject.toml', rewritten_changed)
        self.assertIn('compatibility', rewritten_lanes)

    def test_shallow_clone_without_merge_parents_fails_open(self):
        self.write('docs/en/guide.mdx')
        self.commit()
        with tempfile.TemporaryDirectory() as shallow_dir:
            shallow = Path(shallow_dir) / 'shallow'
            subprocess.check_output(['git', 'clone', '--depth', '1', f'file://{self.root}', str(shallow)], text=True)
            output = Path(shallow_dir) / 'outputs'
            shallow_head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=shallow, text=True).strip()
            subprocess.run(
                [sys.executable, str(CLASSIFIER)],
                cwd=shallow,
                env={
                    **os.environ,
                    'EVENT_NAME': 'pull_request',
                    'BASE_SHA': self.base,
                    'PR_HEAD_SHA': shallow_head,
                    'GITHUB_OUTPUT': str(output),
                    'GITHUB_STEP_SUMMARY': '',
                },
                check=True,
            )
            outputs = dict(line.split('=', 1) for line in output.read_text().splitlines())
            self.assertEqual(outputs['compatibility'], 'true')
            self.assertEqual(outputs['workflows'], 'true')

    def test_all_e2e_imported_tools_trigger_e2e_lane(self):
        classify = runpy.run_path(str(CLASSIFIER))['classify']
        imported = set()
        for path in sorted((ROOT / 'tests/e2e').rglob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                else:
                    continue
                for name in names:
                    if name == 'tools' or name.startswith('tools.'):
                        candidate = Path(*name.split('.')).with_suffix('.py')
                        if (ROOT / candidate).is_file():
                            imported.add(candidate.as_posix())
        self.assertTrue(imported)
        for tool_path in sorted(imported):
            with self.subTest(tool_path=tool_path):
                lanes = classify([tool_path])
                self.assertIn('box', lanes)
                self.assertIn('core', lanes)


class MandatoryEvidenceTests(unittest.TestCase):
    def test_junit_requires_nonempty_success_and_rejects_a_skipped_or_failed_case(self):
        with tempfile.TemporaryDirectory() as temp:
            report = Path(temp) / 'report.xml'
            with self.assertRaises(FileNotFoundError):
                verify_report(report)
            for xml in (
                '<testsuites/>',
                '<broken',
                '<testcase name="x"><failure/></testcase>',
                '<testcase name="x"><error/></testcase>',
                '<testcase name="x"><skipped type="pytest.xfail"/></testcase>',
            ):
                with self.subTest(xml=xml):
                    report.write_text(xml)
                    with self.assertRaises((ValueError, SyntaxError)):
                        verify_report(report)
            report.write_text('<testsuite><testcase name="x"/></testsuite>')
            self.assertEqual(verify_report(report), 1)


if __name__ == '__main__':
    unittest.main()
