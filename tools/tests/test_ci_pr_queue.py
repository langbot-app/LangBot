"""Exercise the actual PR planner and the base-only cancellation script offline."""

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from tools.ci_core_tests import build_plan, focused_unit_targets, removed_service_marker, verify_gate


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / '.github/workflows'
CLASSIFIER = runpy.run_path(str(ROOT / '.github/actions/classify-test-changes/classify.py'))
UNIT = 'tests/unit_tests/pipeline/test_aggregator.py'


def plan(paths, *, draft=False, event='pull_request'):
    lanes = CLASSIFIER['classify'](paths) if paths else CLASSIFIER['ALL']
    flags = {key.upper(): json.dumps(key in lanes) for key in CLASSIFIER['LANES']}
    with patch.dict(
        os.environ, GITHUB_EVENT_NAME=event, PR_DRAFT=json.dumps(draft), CHANGED_PATHS=json.dumps(paths), **flags
    ):
        return build_plan()


class PrQueueTests(unittest.TestCase):
    def test_only_ordinary_modules_get_the_focused_plan(self):
        paths = [
            UNIT,
            'tests/unit_tests/workflow/test_activity.py',
            'tests/unit_tests/platform/test_lark_activity.py',
            'tests/unit_tests/api/service/test_agent_service.py',
        ]
        result = plan(paths)
        self.assertTrue(result['collect_unit'])
        self.assertEqual(result['unit_targets'], ['tests/smoke', *sorted(paths)])
        self.assertEqual([k for k, v in result['selection'].items() if v], ['test'])
        self.assertFalse(result['runtime_contracts'])
        self.assertEqual(result['startup_lanes'], [])
        needs = {k: {'result': 'success' if v else 'skipped'} for k, v in result['selection'].items()}
        needs['plan'] = {'result': 'success', 'outputs': {'selection': json.dumps(result['selection'])}}
        verify_gate(needs)
        needs['test']['result'] = 'skipped'
        with self.assertRaises(ValueError):
            verify_gate(needs)

    def test_includes_transitive_imports_and_falls_back_on_shared_helpers(self):
        with patch.dict(os.environ), tempfile.TemporaryDirectory() as tmp:
            os.environ.pop('UNIT_DIFF_BASE', None)  # This synthetic module tree has no Git history.
            root = Path(tmp)
            folder = root / 'tests/unit_tests/pipeline'
            folder.mkdir(parents=True)
            (root / UNIT).touch()
            (folder / 'test_first.py').write_text('from .test_aggregator import setup')
            (folder / 'test_second.py').write_text('from . import test_first')
            (folder / 'test_other.py').touch()
            self.assertEqual(
                focused_unit_targets([UNIT], root),
                [UNIT, 'tests/unit_tests/pipeline/test_first.py', 'tests/unit_tests/pipeline/test_second.py'],
            )
            (folder / 'conftest.py').write_text('from .test_second import setup')
            self.assertEqual(focused_unit_targets([UNIT], root), [])

    def test_legacy_root_helpers_cover_runtime_imports_too(self):
        path = 'tests/unit_tests/test_pipeline_activity.py'
        with patch.dict(os.environ), tempfile.TemporaryDirectory() as tmp:
            os.environ.pop('UNIT_DIFF_BASE', None)  # This synthetic module tree has no Git history.
            root = Path(tmp)
            folder = root / 'tests/unit_tests/platform'
            folder.mkdir(parents=True)
            (root / path).touch()
            (folder / 'test_lark_activity.py').write_text(
                'def test_notice():\n    from tests.unit_tests.test_pipeline_activity import setup\n'
            )
            self.assertCountEqual(
                focused_unit_targets([path], root), [path, 'tests/unit_tests/platform/test_lark_activity.py']
            )
        result = plan([path])
        self.assertTrue(result['collect_unit'])
        self.assertTrue(result['selection']['api-contracts'])

    def test_fallback_keeps_existing_contracts(self):
        for path in (
            'tests/conftest.py',
            'tests/unit_tests/pipeline/helpers.py',
            'tests/unit_tests/pipeline/test_deleted.py',
            'tests/integration/box/test_box.py',
            'src/langbot/pkg/pipeline/aggregator.py',
            'pyproject.toml',
        ):
            with self.subTest(path=path):
                result = plan([UNIT, path])
                self.assertTrue(result['selection']['box-integration'])
                self.assertTrue(result['selection']['local-agent-contracts'])

    def test_service_cases_cannot_be_replaced_by_collection(self):
        for name in ('test_monitoring_sessions.py', 'test_cli_diagnostics.py'):
            with self.subTest(name=name):
                result = plan(['tests/unit_tests/api/service/' + name])
                self.assertTrue(result['selection']['postgres-contracts'])
                self.assertTrue(result['selection']['api-contracts'])
                self.assertTrue(result['runtime_contracts'])

    def test_service_marker_removed_or_unreadable_base_keeps_contracts(self):
        with patch.dict(os.environ, UNIT_DIFF_BASE='a' * 40):
            for rc, diff, expected in (
                (0, '-@pytest.mark.postgres', True),
                (0, '-pytestmark = [pytest.mark.session_summary]', True),
                (0, '-@pytest.mark.parametrize("mode", [1])', False),
                (128, '', True),
            ):
                with patch('subprocess.run', return_value=subprocess.CompletedProcess([], rc, diff)):
                    self.assertEqual(removed_service_marker([UNIT], ROOT), expected)

    def test_draft_defers_matrix_and_ready_restores_it(self):
        paths = ['pyproject.toml', UNIT]
        draft = plan(paths, draft=True)
        self.assertEqual([k for k, v in draft['selection'].items() if v], ['test'])
        self.assertIn(UNIT, draft['unit_targets'])
        self.assertEqual(draft['python_versions'], ['3.12'])
        ready = plan(paths)
        self.assertTrue(ready['selection']['unit-shards'])
        self.assertTrue(ready['runtime_contracts'])
        self.assertTrue(ready['full_e2e'])
        self.assertEqual(len(ready['python_versions']), 4)
        for event in ('schedule', 'push', 'workflow_dispatch'):
            self.assertEqual(plan([UNIT], event=event, draft=True), plan([UNIT], event=event))
            self.assertFalse(plan([UNIT], event=event)['collect_unit'])
        self.assertEqual(plan([], draft=True), plan([]))

    def test_workflow_wiring(self):
        workflow = yaml.load((WORKFLOWS / 'run-tests.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertIn('ready_for_review', workflow['on']['pull_request']['types'])
        jobs = workflow['jobs']
        env = jobs['plan']['steps'][-1]['env']
        self.assertIn('github.event.pull_request.draft', env['PR_DRAFT'])
        self.assertIn('github.event.pull_request.base.sha', env['UNIT_DIFF_BASE'])
        self.assertIn('collect_unit', jobs['plan']['outputs'])
        collect = next(s for s in jobs['test']['steps'] if '--collect-only' in s.get('run', ''))
        self.assertIn('tests/unit_tests', collect['run'])
        self.assertNotIn('continue-on-error', collect)
        self.assertIn('needs.plan.outputs.collect_unit', collect['if'])

    def test_cleanup_uses_only_trusted_metadata(self):
        config = yaml.load((WORKFLOWS / 'close-pr-checks.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(config['on'], {'pull_request_target': {'types': ['closed']}})
        self.assertEqual(config['permissions'], {'actions': 'write', 'pull-requests': 'read'})
        steps = config['jobs']['cleanup']['steps']
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]['uses'], 'actions/github-script@v7')
        script = steps[0]['with']['script']
        self.assertNotIn('${{', script)
        if not shutil.which('node'):
            self.skipTest('Node is needed to exercise github-script locally')
        fixture = (
            """
const assert = require('node:assert/strict');
const pr = {number: 42, head:{sha:'abc',ref:'branch',repo:{id:4}}, created_at:'2027-01-01T10:00:00Z',
  closed_at:'2027-01-01T12:00:00Z', state:'closed'};
const context = {repo:{owner:'test',repo:'app'},payload:{repository:{id:4},pull_request:pr}};
const core = {info:()=>{}};
const link = {number:42,base:{repo:{id:4}}};
const run = {event:'pull_request',path:'.github/workflows/run-tests.yml',run_attempt:1,
  head_sha:'abc',head_repository:{id:4},head_branch:'branch',status:'queued',pull_requests:[link],created_at:'2027-01-01T11:58:00Z'};
const changes = [{}, {status:'in_progress'}, {event:'push'}, {event:'schedule'}, {event:'workflow_dispatch'},
  {event:'pull_request_target'}, {head_sha:'other'}, {pull_requests:[]}, {pull_requests:[link,link]},
  {pull_requests:[{...link,number:41}]}, {pull_requests:[{number:42,base:{repo:{id:5}}}]},
  {status:'completed'}, {run_attempt:2}, {path:'.github/workflows/build-dev-image.yaml'},
  {head_branch:'other'}, {head_repository:{id:5}}, {created_at:'2027-01-01T09:00:00Z'},
  {created_at:'2027-01-01T13:00:00Z'}, {status:'in_progress'}];
const runs = changes.map((delta,id)=>({...run,id,...delta}));
const cancelled = [];
let current = pr;
let matching = [pr, {number:41}];
const actions = {listWorkflowRunsForRepo(){},
  getWorkflowRun:async ({run_id:i})=>({data:i===runs.length-1?{...runs[i],status:'completed'}:runs[i]}),
  cancelWorkflowRun:async ({run_id})=>cancelled.push(run_id)};
const github = {paginate:async (_,opts)=>{assert.equal(opts.head_sha,pr.head.sha);return runs},
  rest:{actions,pulls:{get:async()=>({data:current}),list:async opts=>{
    assert.equal(opts.head,'test:branch');assert.equal(opts.state,'all');return {data:matching};
  }}}};
async function cleanup(){
"""
            + script
            + """
}
(async()=>{
  await cleanup();assert.deepEqual(cancelled,[]);
  matching=[pr];
  current = {...pr,state:'open'};await cleanup();
  current = {...pr,closed_at:'2027-01-01T14:00:00Z'};await cleanup();
  assert.deepEqual(cancelled,[]);
  current=pr;
  await cleanup();assert.deepEqual(cancelled,[0,1,7]);
  cancelled.length=0;
  actions.getWorkflowRun=async ({run_id:i})=>({data:{...runs[i],run_attempt:2}});
  await cleanup();assert.deepEqual(cancelled,[]);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        )
        subprocess.run(['node', '-e', fixture], check=True, timeout=10)
