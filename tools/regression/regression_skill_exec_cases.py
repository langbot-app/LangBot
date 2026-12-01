"""Load and execute a real Skill inside a disposable Pipeline turn."""

import copy
from datetime import datetime, timezone
from functools import partial
import json
import time

from tools.entrypoints.regression_suite import resolve
from tools.regression.regression_api_checks import check, expected_access, request, unique_name, user_headers
from tools.regression.regression_local_cases import api, require
from tools.regression.resource_cleanup import cleanup, journal


INSTRUCTIONS_MARKER = 'LANGBOT_SKILL_INSTRUCTIONS_MARKER'
RESULT_MARKER = 'LANGBOT_SKILL_EXEC_OK'
RUNNER = 'plugin:langbot-team/LocalAgent/default'


def skill_exec_pipeline(suite, row):
    """Publish a disposable Skill, bind it to one Pipeline and prove the real turn loads it."""
    headers = user_headers(suite)
    call = partial(request, suite, row, headers=headers)
    skill_name = unique_name()
    pipeline_name = unique_name()
    skill_path = '/api/v1/skills/' + skill_name
    instructions = f'Read this marker before answering: {INSTRUCTIONS_MARKER}'
    skill_owned = {'kind': 'skill', 'name': skill_name, 'state': 'creating'}
    pipeline_owned = {'kind': 'pipeline', 'name': pipeline_name, 'state': 'creating'}
    row.setdefault('owned_resources', []).extend([skill_owned, pipeline_owned])
    journal(suite, row)

    def remove_skill():
        if skill_owned['state'] == 'deleted':
            return
        if 'uuid' not in skill_owned:
            catalog = call('GET', '/api/v1/skills')['skills']
            matches = [item for item in catalog if item.get('name') == skill_name]
            require(len(matches) <= 1, 'Ambiguous owned Skill identity')
            if not matches:
                skill_owned['state'] = 'absent'
                return
        status, _ = api(suite, 'GET', skill_path, headers=headers)
        if status == 404:
            skill_owned['state'] = 'deleted'
            return
        require(status == 200, 'Cannot read the owned Skill before cleanup')
        request(suite, row, 'DELETE', skill_path, headers=headers)
        verify_absent(skill_path, 'cleanup_skill_absent', 'Verify the disposable Skill was removed.')
        skill_owned['state'] = 'deleted'

    def remove_pipeline():
        if pipeline_owned['state'] == 'deleted':
            return
        path = '/api/v1/pipelines/' + pipeline_owned.get('uuid', '')
        if 'uuid' not in pipeline_owned:
            catalog = call('GET', '/api/v1/pipelines')['pipelines']
            matches = [item for item in catalog if item.get('name') == pipeline_name]
            require(len(matches) <= 1, 'Ambiguous owned Pipeline identity')
            if not matches:
                pipeline_owned['state'] = 'absent'
                return
            pipeline_owned['uuid'] = matches[0]['uuid']
            path = '/api/v1/pipelines/' + pipeline_owned['uuid']
            journal(suite, row)
        status, _ = api(suite, 'GET', path, headers=headers)
        if status == 404:
            pipeline_owned['state'] = 'deleted'
            return
        require(status == 200, 'Cannot read the owned Pipeline before cleanup')
        request(suite, row, 'DELETE', path, headers=headers)
        verify_absent(path, 'cleanup_pipeline_absent', 'Verify the disposable Pipeline was removed.')
        pipeline_owned['state'] = 'deleted'

    def verify_absent(path, name, reason):
        started = datetime.now(timezone.utc)
        status, payload = api(suite, 'GET', path, headers=headers)
        check(
            row,
            name,
            status == 404 and payload.get('code') not in (None, 0),
            'Deleted resource remains visible',
        )
        expected_access(suite, row, 'GET', path, 404, started, reason)

    try:
        created = call(
            'POST',
            '/api/v1/skills',
            {
                'name': skill_name,
                'description': 'Disposable Skill execution fixture',
                'display_name': 'Disposable Skill execution fixture',
                'instructions': instructions,
            },
        )['skill']
        skill_owned['state'] = 'created'
        journal(suite, row)
        readback = call('GET', skill_path)['skill']
        check(
            row,
            'skill_published',
            created.get('name') == skill_name
            and readback.get('name') == skill_name
            and readback.get('instructions') == instructions,
            'Published Skill does not carry the disposable instructions',
        )

        template = next(item for item in suite.profile['resources'] if item['id'] == 'chat_pipeline')
        config = resolve(copy.deepcopy(template['body']['config']), suite.variables)
        config['ai']['runner_config'][RUNNER]['model'] = {
            'primary': suite.variables['skill_exec_model'],
            'fallbacks': [],
        }
        pipeline_uuid = call(
            'POST',
            '/api/v1/pipelines',
            {
                'name': pipeline_name,
                'description': 'Disposable Skill execution fixture',
                'config': config,
                'extensions_preferences': {
                    'enable_all_plugins': True,
                    'enable_all_mcp_servers': True,
                    'enable_all_skills': False,
                    'skills': [skill_name],
                    'plugins': [],
                    'mcp_servers': [],
                    'mcp_resources': [],
                },
            },
        )['uuid']
        pipeline_owned.update(uuid=pipeline_uuid, state='created')
        journal(suite, row)
        path = '/api/v1/pipelines/' + pipeline_uuid
        pipeline = call('GET', path)['pipeline']
        preferences = pipeline.get('extensions_preferences') or {}
        check(
            row,
            'skill_binding_persisted',
            preferences.get('enable_all_skills') is False and preferences.get('skills') == [skill_name],
            'Pipeline did not persist the explicit Skill binding',
        )

        reply = call(
            'POST',
            path + '/run',
            {'message': f'LB_MOCK_SCOPE={skill_name} Run the disposable Skill execution scenario'},
        )
        check(
            row,
            'skill_run_completed',
            reply.get('status') == 'completed' and RESULT_MARKER in str(reply.get('reply', '')),
            'Bound Pipeline turn did not complete with the Skill execution marker',
        )

        def activation_records():
            payload = call(
                'GET',
                '/api/v1/monitoring/tool-calls?pipelineId=' + pipeline_uuid + '&limit=50',
            )
            return [item for item in payload['tool_calls'] if item.get('tool_name') == 'activate']

        deadline = time.monotonic() + suite.timeout(30)
        while True:
            records = activation_records()
            if records:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError('Skill activation tool call did not reach the monitoring API')
            time.sleep(0.2)
        record = records[0]
        check(
            row,
            'skill_activation_observed',
            len(records) == 1
            and record.get('pipeline_id') == pipeline_uuid
            and record.get('tool_source') == 'skill'
            and record.get('status') == 'success'
            and skill_name in json.dumps(record.get('arguments'), ensure_ascii=False)
            and INSTRUCTIONS_MARKER in json.dumps(record.get('result'), ensure_ascii=False),
            'Monitoring did not record the exact successful Skill activation with its instructions',
        )

        request(suite, row, 'DELETE', path, headers=headers)
        verify_absent(path, 'pipeline_deleted_absent', 'Verify the disposable Pipeline was deleted.')
        pipeline_owned['state'] = 'deleted'
        journal(suite, row)
        request(suite, row, 'DELETE', skill_path, headers=headers)
        verify_absent(skill_path, 'skill_deleted_absent', 'Verify the disposable Skill was deleted.')
        skill_owned['state'] = 'deleted'
        journal(suite, row)
        return {'result': RESULT_MARKER}
    finally:
        cleanup(suite, row, 'cleanup_skill_execution_pipeline', remove_pipeline)
        cleanup(suite, row, 'cleanup_skill_execution_skill', remove_skill)


CASES = {'skill_exec_pipeline': skill_exec_pipeline}
