"""Local test suggestions use the actual CI classifier and Git change set."""

import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from tools.ci_core_tests import ROOT, changed_paths, suggest


class SuggestTests(unittest.TestCase):
    def test_branch_worktree_and_untracked_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                subprocess.run(['git', *args], cwd=root, check=True)

            git('init', '-q')
            git('config', 'user.name', 'CI')
            git('config', 'user.email', 'ci@example.invalid')
            for name in ('old', 'deleted', 'edited', 'staged'):
                (root / name).write_text('base')
            git('add', '.')
            git('commit', '-qm', 'base')
            git('branch', 'feature')
            (root / 'upstream').write_text('base branch only')
            git('add', '.')
            git('commit', '-qm', 'upstream')
            git('branch', 'upstream')
            git('checkout', '-q', 'feature')
            git('mv', 'old', 'new name')
            git('commit', '-qm', 'move')
            (root / 'deleted').unlink()
            (root / 'edited').write_text('unstaged')
            (root / 'staged').write_text('index')
            git('add', 'staged')
            (root / 'staged').write_text('base')
            (root / '.git/info/exclude').write_text('ignored\n')
            (root / 'ignored').touch()
            (root / 'new\nfile').touch()
            self.assertCountEqual(
                changed_paths('upstream', root), ['old', 'new name', 'deleted', 'edited', 'staged', 'new\nfile']
            )

    def test_cli_suggests_focused_and_cross_component_checks(self):
        source = 'src/langbot/pkg/agent/runner/resource_builder.py'
        bot = 'src/langbot/pkg/platform/botmgr.py'
        command = [sys.executable, 'tools/ci_core_tests.py', 'suggest', '--paths', source, bot]
        data = json.loads(subprocess.check_output(command, cwd=ROOT))
        self.assertIn('sdk', data['lanes'])
        self.assertTrue(all(item['reason'] for item in data['commands']))
        checks = [shlex.split(item['command']) for item in data['commands']]
        self.assertIn('tests/unit_tests/agent/test_resource_builder.py', checks[0])
        self.assertTrue(any('tests/unit_tests/platform' in check for check in checks))
        self.assertTrue(any('sdk_core' in check for check in checks))
        workflow = 'tests/e2e/test_workflow_e2e.py::test_workflow_command_and_webhook_triggers'
        self.assertTrue(any(workflow in check for check in checks))

    def test_edge_runtime_crosses_api_and_runner_without_a_paired_binary_in_the_fast_suite(self):
        from tools.ci_core_tests import select_core_tests

        gateway = 'tests/integration/api/test_runtime_gateway.py'
        operations = 'tests/unit_tests/agent/test_runtime_operations.py'
        paired = 'tests/e2e/test_lbctl_runtime.py'
        knowledge = 'tests/e2e/test_lbctl_knowledge.py'
        files = 'tests/e2e/test_runtime_file_delivery.py'
        release = 'tests/unit_tests/agent/test_harness_release.py'
        for path in (
            'src/langbot/pkg/agent/runner/runtime_gateway.py',
            'src/langbot/pkg/api/http/controller/groups/runtimes.py',
            'src/langbot/pkg/api/application/runtime_operations.py',
            gateway,
            operations,
            paired,
            knowledge,
            files,
            'tests/e2e/utils/file_acp_peer.py',
            'tests/e2e/utils/codex_order_app_server.py',
            release,
            'scripts/build/sign_runtime_harnesses.py',
            'src/langbot/pkg/entity/runtime_harness.py',
        ):
            with self.subTest(path=path):
                result = suggest([path])
                self.assertTrue({'core', 'permissions', 'frontend', 'persistence', 'box'} <= set(result['lanes']))
                unit, integration = select_core_tests([path], False, ROOT)
                self.assertTrue(any(Path(operations).is_relative_to(root) for root in unit))
                self.assertTrue(any(Path(gateway).is_relative_to(root) for root in integration))
                self.assertNotIn(paired, unit + integration)
                self.assertNotIn(knowledge, unit + integration)
                self.assertNotIn(files, unit + integration)
                self.assertTrue(any(Path(release).is_relative_to(root) for root in unit))
                self.assertTrue(
                    any(
                        knowledge in c['command'] and files in c['command'] and 'WHEELHOUSE' in c['reason']
                        for c in result['commands']
                    )
                )
                commands = [c for c in result['commands'] if paired in c['command']]
                self.assertEqual(len(commands), 1)
                self.assertIn('LANGBOT_TEST_LBCTL', commands[0]['reason'])
        mixed = suggest([gateway, paired, operations, 'tests/unit_tests/agent/test_id.py'])
        focused = next(c for c in mixed['commands'] if c['reason'] == 'Changed tests and same-name unit tests.')
        self.assertEqual(shlex.split(focused['command'])[6:], ['tests/unit_tests/agent/test_id.py'])

    def test_removed_test_broadens_selection_without_suggesting_a_missing_file(self):
        removed = 'tests/unit_tests/agent/test_removed.py'
        moved = 'tests/unit_tests/agent/test_resource_builder.py'
        data = suggest([removed, moved])
        checks = [shlex.split(item['command']) for item in data['commands']]
        self.assertIn(moved, checks[0])
        self.assertFalse(any(removed in check for check in checks))
        self.assertTrue(any('tests/unit_tests' in check for check in checks))

    def test_empty_and_docs_only_changes_do_not_imply_acceptance(self):
        for paths in ([], ['docs/en/intro.mdx'], ['web/src/main.tsx']):
            with self.subTest(paths=paths):
                data = suggest(paths)
                self.assertEqual(data['commands'], [])
                self.assertTrue(data['notes'])
        with self.assertRaises(ValueError):
            suggest(['../other/test_external.py'])

    def test_plugin_page_inputs_select_browser_checks(self):
        for path in ('examples/plugin-page-ui/index.html', 'sdk/src/langbot_plugin/assets/langbot-page-ui.css'):
            with self.subTest(path=path):
                data = suggest([path])
                self.assertIn('frontend', data['lanes'])
                self.assertTrue(any('plugin-page-auth.spec.ts' in item['command'] for item in data['commands']))

    def test_retry_policy_suggests_wire_attempts_before_service_suites(self):
        target = 'tests/unit_tests/provider/test_mock_llm_fault_amplification.py'
        for source in ('request_policy.py', 'requester.py', 'requesters/litellmchat.py'):
            with self.subTest(source=source):
                files = ['src/langbot/pkg/provider/modelmgr/' + source]
                checks = [row['command'] for row in suggest(files)['commands']]
                self.assertIn(target, ' '.join(checks[:2]))
                changed = suggest([*files, target])
                self.assertEqual(sum(target in row['command'] for row in changed['commands']), 1)

    def test_langrag_targets_the_plugin_and_docker_commands_are_unique(self):
        result = suggest(['plugins/KnowledgeEngine/LangRAG/main.py'])
        commands = [row['command'] for row in result['commands']]
        self.assertTrue(any('cd plugins/KnowledgeEngine/LangRAG' in cmd for cmd in commands))
        self.assertFalse(any('test_local_runner_fake_provider' in cmd for cmd in commands))
        self.assertTrue(any('test_knowledge_customer_journey' in cmd for cmd in commands))

        target = 'tests/integration/box/test_outbox_export.py'
        result = suggest(['tests/utils/box.py', target, 'tools/base/http_bot.py'])
        commands = [row['command'] for row in result['commands']]
        self.assertEqual(sum(cmd.endswith(target) for cmd in commands), 1)
        self.assertTrue(any('test_http_bot_plugin_lifecycle' in cmd for cmd in commands))
