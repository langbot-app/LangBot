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

    def test_run_files_exercise_storage_and_transport(self):
        for source, target in (
            ('input_spool.py', 'test_run_input_snapshot.py'),
            ('run_inputs.py', 'test_task_inputs.py'),
            ('run_journal.py', 'test_task_receipts.py'),
            ('run_ledger_store.py', 'test_task_lifecycle.py'),
            ('handoff.py', 'test_event_handoff.py'),
            ('run_ledger_store.py', 'test_handoff_ledger.py'),
            ('output_files.py', 'test_register_run_output.py'),
            ('run_context.py', 'test_register_run_output.py'),
            ('run_context.py', 'test_run_input_snapshot.py'),
        ):
            checks = suggest(['src/langbot/pkg/agent/runner/' + source])
            self.assertTrue({'box', 'persistence', 'permissions'}.issubset(checks['lanes']))
            self.assertTrue(any(target in item['command'] for item in checks['commands']))
        checks = suggest(['sdk/src/langbot_plugin/box/file_batches.py'])
        for target in ('test_file_batches.py', 'test_network_file_plugin_runtime.py'):
            self.assertTrue(any(target in item['command'] for item in checks['commands']))

    def test_run_file_actions_select_storage_contracts(self):
        for source in (
            'src/langbot/pkg/plugin/output_file_actions.py',
            'sdk/src/langbot_plugin/api/proxies/runner/outputs.py',
        ):
            checks = suggest([source])
            self.assertTrue(any('test_register_run_output.py' in item['command'] for item in checks['commands']))

    def test_plugin_delegation_runs_without_an_official_consumer(self):
        for source in ('assignment.py', 'delegation.py'):
            plan = suggest(['src/langbot/pkg/agent/' + source])
            self.assertTrue({'persistence', 'permissions'}.issubset(plan['lanes']))
            for target in ('test_delegation.py', 'test_event_handoff.py', 'p0_permissions'):
                self.assertTrue(any(target in item['command'] for item in plan['commands']))

    def test_direct_delegation_selects_the_installed_board(self):
        for source in ('plugins/misc/AgentTeam/main.py', 'src/langbot/pkg/agent/runner/handoff.py'):
            checks = suggest([source])
            self.assertTrue({'core', 'permissions'}.issubset(checks['lanes']))
            commands = ' '.join(item['command'] for item in checks['commands'])
            self.assertIn('tests/e2e/test_agent_team_delegation.py', commands)
            self.assertIn('agent_team_journey', commands)

    def test_public_files_exercise_an_installed_runner_without_sandbox_or_cli(self):
        target = 'tests/e2e/test_runner_public_files.py'
        for source in (
            target,
            'tests/e2e/utils/public_file_runner.py',
            'sdk/src/langbot_plugin/api/agent_tools/run_files.py',
            'sdk/src/langbot_plugin/api/definition/components/runner/runner.py',
            'src/langbot/pkg/agent/runner/output_files.py',
            'src/langbot/pkg/agent/runner/platform_tools.py',
            'src/langbot/pkg/agent/runner/runtime_files.py',
            'src/langbot/pkg/plugin/handler.py',
        ):
            with self.subTest(path=source):
                checks = suggest([source])
                commands = [shlex.split(item['command']) for item in checks['commands'] if target in item['command']]
                self.assertEqual([args[-3:] for args in commands], [[target, '--required-suite', 'runner_files']])

    def test_checkpoint_paths_select_storage_and_runtime(self):
        for source in (
            'src/langbot/pkg/api/application/assistant_operations.py',
            'src/langbot/pkg/box/checkpoint_history.py',
            'sdk/src/langbot_plugin/box/durable_workspaces.py',
            'tests/unit_tests/box/test_managed_workspace_checkpoint.py',
        ):
            plan = suggest([source])
            self.assertTrue({'box', 'persistence', 'permissions', 'sdk'}.issubset(plan['lanes']))
            commands = ' '.join(item['command'] for item in plan['commands'])
            self.assertIn('test_workspace_checkpoints.py', commands)
            self.assertIn('tests/box/test_managed_workspace_checkpoint.py', commands)
            self.assertIn('--extra opensandbox', ' '.join(plan['notes']))
            self.assertIn('LANGBOT_TEST_WORKSPACE_CHECKPOINT=1', ' '.join(plan['notes']))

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
        for paths in ([], ['docs/en/intro.mdx']):
            with self.subTest(paths=paths):
                data = suggest(paths)
                self.assertEqual(data['commands'], [])
                self.assertTrue(data['notes'])
        with self.assertRaises(ValueError):
            suggest(['../other/test_external.py'])

    def test_browser_changes_suggest_the_installed_pr_suite(self):
        for path in ('web/src/main.tsx', 'tests/daily/browser_models.py', 'plugins/KnowledgeEngine/LangRAG/main.py'):
            with self.subTest(path=path):
                checks = [shlex.split(item['command']) for item in suggest([path])['commands']]
                self.assertEqual(
                    sum(
                        c[-3:] == ['tests/daily/test_browser_journeys.py', '--required-suite', 'browser_pr']
                        for c in checks
                    ),
                    1,
                )

    def test_plugin_page_inputs_select_browser_checks(self):
        for path in ('examples/plugin-page-ui/index.html', 'sdk/src/langbot_plugin/assets/langbot-page-ui.css'):
            with self.subTest(path=path):
                data = suggest([path])
                self.assertIn('frontend', data['lanes'])
                self.assertTrue(any('plugin-page-auth.spec.ts' in item['command'] for item in data['commands']))

    def test_daily_browser_groups_follow_the_changed_surface(self):
        for path, expected in (
            ('web/src/app/home/components/assistant/WorkspaceAssistant.tsx', {'assistant'}),
            ('src/langbot/pkg/api/http/service/assistant_records.py', {'assistant'}),
            ('web/src/app/home/add-extension/page.tsx', {'extensions', 'pluginpages', 'catalog'}),
            ('web/src/app/home/agents/AgentDetailContent.tsx', {'extensions'}),
            ('web/src/app/home/components/space-share/ShareSkillDialog.tsx', {'extensions', 'connected'}),
            (
                'web/src/app/home/pipelines/components/pipeline-form/PipelineFormComponent.tsx',
                {'console', 'sequences', 'editors'},
            ),
            ('web/src/app/home/plugins/PluginDetailContent.tsx', {'pluginpages'}),
            ('src/langbot/pkg/api/http/controller/groups/plugins.py', {'pluginpages', 'restore', 'editors', 'catalog'}),
            (
                'web/src/app/home/plugins/components/plugin-installed/plugin-form/PluginForm.tsx',
                {'pluginpages', 'editors'},
            ),
            ('web/src/app/home/knowledge/page.tsx', {'editors'}),
            ('web/src/app/home/components/space-share/PromptLibraryToolbar.tsx', {'sharing'}),
            ('web/src/app/home/components/space-share/ShareToSpaceDialog.tsx', {'extensions', 'sharing', 'connected'}),
            ('web/src/app/home/workflows/market/ShareWorkflowDialog.tsx', {'sharing', 'connected'}),
            ('src/langbot/pkg/plugin/tombstone.py', {'restore'}),
            ('tests/daily/browser_pluginpages.py', {'pluginpages', 'restore', 'editors'}),
            ('web/src/app/home/components/alerts/AlertsPanel.tsx', {'workspace'}),
            ('web/src/app/home/components/settings-dialog/SettingsDialog.tsx', {'workspace'}),
            ('src/langbot/pkg/api/http/controller/groups/alerts.py', {'workspace'}),
            ('src/langbot/pkg/api/http/service/session_push.py', {'bot'}),
            ('tests/daily/browser_bot.py', {'bot'}),
            ('web/tests/daily/http-bot.ts', {'survey', 'bot', 'editors'}),
            ('web/src/app/home/bots/components/bot-form/BotForm.tsx', {'bot', 'editors'}),
            ('web/src/app/home/components/entity-basic-info/EntityBasicInfoDialog.tsx', {'editors'}),
            (
                'web/src/app/home/pipelines/components/pipeline-extensions/PipelineExtension.tsx',
                {'editors', 'sequences'},
            ),
            ('src/langbot/pkg/api/http/service/config_revision.py', {'editors'}),
            ('web/src/app/home/components/models-dialog/component/provider-form/ProviderForm.tsx', {'editors'}),
            ('web/src/app/home/knowledge/components/kb-form/KBForm.tsx', {'editors'}),
            ('web/src/app/home/workflows/WorkflowDetailContent.tsx', {'editors'}),
            ('web/src/app/home/schedules/ScheduleEditor.tsx', {'editors'}),
            ('web/src/app/home/components/home-sidebar/FeedbackPopover.tsx', {'survey', 'console'}),
            ('web/src/app/home/components/survey/SurveyWidget.tsx', {'survey'}),
            ('plugins/misc/FAQManager/main.py', {'pluginpages', 'restore'}),
            ('web/tests/daily/workspace.spec.ts', {'workspace'}),
            ('web/src/app/wizard/page.tsx', {'console', 'discovery'}),
            ('web/src/app/home/components/account-settings-dialog/TotpEnrollDialog.tsx', {'authenticator'}),
            (
                'web/src/app/home/components/account-settings-dialog/AccountSettingsPanel.tsx',
                {'accounts', 'authenticator', 'connected'},
            ),
            ('web/src/app/home/components/assistant/AssistantSandbox.tsx', {'assistant', 'sandbox'}),
            ('web/src/app/register/page.tsx', {'console', 'registration'}),
            ('web/src/app/home/bots/components/bot-form/PlatformCommandRegistration.tsx', {'bot', 'commands'}),
            ('web/src/app/home/pipelines/PipelineMigration.tsx', {'sequences', 'chatmigration'}),
            ('tests/daily/browser_platform.py', {'platform', 'chatmigration'}),
            ('tests/daily/peer_core.py', {'devices', 'catalog', 'connected', 'commands'}),
            ('tests/daily/browser_connected.py', {'connected', 'spaceinit'}),
            ('web/tests/daily/space-login.ts', {'connected', 'spaceinit'}),
            ('tests/daily/device_peer.py', {'devices'}),
            ('web/src/app/home/bots/page.tsx', {'bot'}),
            ('web/src/app/home/pipelines/components/debug-dialog/DebugDialog.tsx', {'media', 'sequences'}),
        ):
            with self.subTest(path=path):
                args = [
                    shlex.split(item['command'])[-1]
                    for item in suggest([path])['commands']
                    if 'Daily journey' in item['reason']
                ]
                self.assertEqual(
                    {arg for arg in args if 'test_browser_roundtrip[' in arg},
                    {f'tests/daily/test_browser_journeys.py::test_browser_roundtrip[{name}]' for name in expected},
                )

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
