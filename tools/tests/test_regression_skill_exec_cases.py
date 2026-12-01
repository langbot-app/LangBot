"""Counterexamples for the disposable Skill execution contract."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.regression.regression_skill_exec_cases import (
    INSTRUCTIONS_MARKER,
    RESULT_MARKER,
    RUNNER,
    skill_exec_pipeline,
)


class _SkillSuite:
    def __init__(self, output):
        self.output = Path(output)
        self.variables = {'skill_exec_model': 'mock-skill-exec', 'workspace_uuid': 'ws-1'}
        self.profile = {
            'resources': [{'id': 'chat_pipeline', 'body': {'config': {'ai': {'runner_config': {RUNNER: {}}}}}}]
        }
        self.env = {'LANGBOT_QA_USER_TOKEN': 'token'}
        self.secrets = ['token']

    def timeout(self, maximum):
        return maximum

    def write(self, name, value):
        path = self.output / name
        path.write_text(json.dumps(value))
        return str(path)


def _run(folder, *, tool_source='skill', tool_result=INSTRUCTIONS_MARKER, run_error=None):
    suite = _SkillSuite(folder)
    state = {'skill': None, 'instructions': None, 'deleted': []}

    def request(_suite, _row, method, path, body=None, headers=None):
        if path == '/api/v1/skills' and method == 'POST':
            state['skill'] = body['name']
            state['instructions'] = body['instructions']
            return {'skill': {'name': body['name']}}
        if path == '/api/v1/skills' and method == 'GET':
            return {'skills': [{'name': state['skill']}]}
        if path == '/api/v1/skills/' + str(state['skill']) and method == 'GET':
            return {'skill': {'name': state['skill'], 'instructions': state['instructions']}}
        if path == '/api/v1/pipelines' and method == 'POST':
            return {'uuid': 'pipe-1'}
        if path == '/api/v1/pipelines' and method == 'GET':
            return {'pipelines': []}
        if path == '/api/v1/pipelines/pipe-1' and method == 'GET':
            return {'pipeline': {'extensions_preferences': {'enable_all_skills': False, 'skills': [state['skill']]}}}
        if path == '/api/v1/pipelines/pipe-1/run':
            if run_error is not None:
                raise run_error
            return {'status': 'completed', 'reply': RESULT_MARKER}
        if path.startswith('/api/v1/monitoring/tool-calls'):
            return {
                'tool_calls': [
                    {
                        'pipeline_id': 'pipe-1',
                        'tool_name': 'activate',
                        'tool_source': tool_source,
                        'status': 'success',
                        'arguments': {'skill_name': state['skill']},
                        'result': tool_result,
                    }
                ]
            }
        if method == 'DELETE':
            state['deleted'].append(path)
            return {}
        raise AssertionError(f'unexpected request {method} {path}')

    def api(_suite, method, path, body=None, headers=None, **_kwargs):
        if method == 'GET' and path in state['deleted']:
            return 404, {'code': 40401}
        return 200, {'code': 0, 'data': {}}

    row = {}

    def execute():
        with (
            patch('tools.regression.regression_skill_exec_cases.request', side_effect=request),
            patch('tools.regression.regression_skill_exec_cases.api', side_effect=api),
            patch('tools.regression.regression_skill_exec_cases.expected_access'),
        ):
            return skill_exec_pipeline(suite, row)

    return suite, state, row, execute


class SkillExecutionCounterexampleTest(unittest.TestCase):
    def test_wrong_tool_source_is_rejected_and_both_resources_are_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            _, state, row, run = _run(folder, tool_source='plugin')
            with self.assertRaises(ValueError):
                run()
        self.assertEqual(row['assertions']['skill_activation_observed'], 'failed')
        self.assertIn('/api/v1/pipelines/pipe-1', state['deleted'])
        self.assertIn('/api/v1/skills/' + state['skill'], state['deleted'])
        self.assertEqual(row['assertions']['cleanup_skill_execution_pipeline'], 'passed')
        self.assertEqual(row['assertions']['cleanup_skill_execution_skill'], 'passed')

    def test_missing_instruction_marker_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            _, _, row, run = _run(folder, tool_result='activation succeeded')
            with self.assertRaises(ValueError):
                run()
        self.assertEqual(row['assertions']['skill_activation_observed'], 'failed')

    def test_run_failure_still_cleans_up_pipeline_and_skill(self):
        with tempfile.TemporaryDirectory() as folder:
            _, state, row, run = _run(folder, run_error=RuntimeError('run failed'))
            with self.assertRaises(RuntimeError):
                run()
        self.assertIn('/api/v1/pipelines/pipe-1', state['deleted'])
        self.assertIn('/api/v1/skills/' + state['skill'], state['deleted'])
        self.assertEqual(row.get('cleanup_errors', []), [])


if __name__ == '__main__':
    unittest.main()
