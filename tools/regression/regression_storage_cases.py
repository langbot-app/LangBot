"""Exercise storage through migrations, a Runner installation and the OneBot wire protocol."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import secrets
import time
from uuid import uuid4
import zipfile

from tools.regression.evidence import declare_expected_log_anomaly
from tools.regression.regression_api_checks import (
    check,
    expected_access,
    owned_resource,
    request,
    unique_name,
    user_headers,
)
from tools.regression.regression_live_cases import OneBotSandboxPeer, _onebot_ws_uri
from tools.regression.regression_local_cases import require
from tools.regression.regression_plugin_lifecycle import upload, wait_task
from tools.regression.resource_cleanup import cleanup


def rejected_request(suite, row, method, path, body=None, *, expected, headers=None):
    started = datetime.now(timezone.utc)
    response = request(suite, row, method, path, body, expected=expected, headers=headers)
    expected_access(suite, row, method, path, expected, started, 'Check the rejected request or absent fixture.')
    return response


def knowledge_migration(suite, row):
    base = '/api/v1/knowledge/migration'
    headers = user_headers(suite)
    expected = {'needed': False, 'internal_kb_count': 0, 'external_kb_count': 0}
    for action in ('execute', 'dismiss'):
        status = request(suite, row, 'GET', base + '/status', headers=headers)
        check(row, 'before_' + action, status == expected, 'Expected a fresh workspace with no pending migration')
        rejected = rejected_request(
            suite, row, 'POST', base + '/' + action, {'install_plugin': False}, expected=400, headers=headers
        )
        check(
            row, action + '_not_needed', rejected['msg'] == 'RAG migration is not needed', 'Unexpected rejection reason'
        )
    status = request(suite, row, 'GET', base + '/status', headers=headers)
    check(row, 'status_preserved', status == expected, 'Migration status changed after dismissal')


def pipeline_migration(suite, row):
    model = suite.variables['chat_model']
    target = 'plugin:langbot-team/LocalAgent/default'
    body = {
        'name': unique_name(),
        'config': {
            'ai': {
                'runner': {'id': '', 'runner': 'local-agent'},
                'local-agent': {'model': model},
            }
        },
    }
    base = '/api/v1/pipelines/_/migration'
    headers = user_headers(suite)

    def preview(uid):
        data = request(suite, row, 'GET', base + '/preview', headers=headers)
        require(data['workspace_uuid'] == suite.variables['workspace_uuid'], 'Preview workspace changed')
        return [item for item in data['items'] if item['pipeline_uuid'] == uid]

    with owned_resource(
        suite, row, '/api/v1/pipelines', body, item_key='pipeline', list_key='pipelines', record_absence=True
    ) as (
        path,
        uid,
    ):
        original = request(suite, row, 'GET', path)['pipeline']['config']
        (item,) = preview(uid)
        check(
            row,
            'preview_ready',
            item['state'] == 'ready' and item['target_runner_id'] == target and bool(item['preview_token']),
            'Legacy pipeline is not ready',
        )
        selection = {'confirmed': True, 'items': [{'pipeline_uuid': uid, 'preview_token': item['preview_token']}]}
        rejected = rejected_request(
            suite, row, 'POST', base + '/execute', {**selection, 'confirmed': False}, expected=400, headers=headers
        )
        unchanged = request(suite, row, 'GET', path)['pipeline']['config']
        check(
            row,
            'confirmation_required',
            rejected['msg'] == 'confirmation_required' and unchanged == original,
            'Unconfirmed migration changed state',
        )
        task_id = request(suite, row, 'POST', base + '/execute', selection, headers=headers)['task_id']
        deadline = time.monotonic() + suite.timeout(60)
        while True:
            task = request(suite, row, 'GET', f'/api/v1/system/tasks/{task_id}', headers=headers)
            if task['runtime']['done']:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError('Pipeline migration did not finish')
            time.sleep(0.2)
        results = task['task_context']['metadata']['results']
        check(
            row,
            'migration_completed',
            task['id'] == task_id
            and not task['runtime']['exception']
            and results == [{'pipeline_uuid': uid, 'state': 'migrated', 'code': None}],
            f'Migration result: {results}',
        )
        migrated = request(suite, row, 'GET', path)['pipeline']['config']['ai']
        (current,) = preview(uid)
        check(
            row,
            'migrated_config',
            current['state'] == 'already_current'
            and current['preview_token'] is None
            and migrated['runner']['id'] == target
            and migrated['runner_config'][target]['model']['primary'] == model,
            'Migrated runner or model changed',
        )
        replay = rejected_request(suite, row, 'POST', base + '/execute', selection, expected=409, headers=headers)
        check(
            row,
            'stale_replay',
            replay['msg'] == 'preview_stale'
            and request(suite, row, 'GET', path)['pipeline']['config']['ai'] == migrated,
            'Replay changed migrated config',
        )
    check(row, 'migration_cleanup', preview(uid) == [], 'Deleted pipeline remains in the preview')


def runner_state(suite, row):
    name = 'StateProbe' + uuid4().hex[:12]
    plugin_path = '/api/v1/plugins/regression-qa/' + name
    fixture = Path(__file__).resolve().parents[1] / 'fixtures/state_runner'
    package = io.BytesIO()
    with zipfile.ZipFile(package, 'w') as archive:
        for path in sorted(fixture.rglob('*')):
            if path.is_file() and '__pycache__' not in path.parts:
                content = path.read_bytes()
                if path.name == 'manifest.yaml':
                    content = content.replace(b'name: StateProbe', b'name: ' + name.encode())
                archive.writestr(str(path.relative_to(fixture)), content)

    def uninstall():
        task = request(suite, row, 'DELETE', plugin_path + '?delete_data=true')
        wait_task(suite, row, task['task_id'], 'succeeded', 'remove_state_probe')
        rejected_request(suite, row, 'GET', plugin_path, expected=404)

    rejected_request(suite, row, 'GET', plugin_path, expected=404)
    try:
        started = datetime.now(timezone.utc)
        upload(suite, row, package.getvalue(), name, permissions_path=plugin_path + '/permissions')
        ready = datetime.now(timezone.utc)
        for pattern, reason in (
            (
                'runtime|RUNTIME.IO|_handle_action||Runtime action delete_plugin failed with ValueError',
                'The installer checks for an old generation of the verified-absent probe.',
            ),
            (
                'runtime|RUNTIME.IO|receive||Skipping non-JSON output on stdio connection',
                'The fresh SDK worker emits a startup line before its protocol handshake.',
            ),
        ):
            declare_expected_log_anomaly(
                suite,
                row,
                pattern=pattern,
                max_count=1,
                case=row['case'],
                reason=reason,
                not_before=started,
                not_after=ready,
            )

        runner = f'plugin:regression-qa/{name}/default'
        body = {'name': unique_name(), 'config': {'ai': {'runner': {'id': runner}, 'runner_config': {runner: {}}}}}
        with owned_resource(
            suite, row, '/api/v1/pipelines', body, item_key='pipeline', list_key='pipelines', record_absence=True
        ) as (
            path,
            _,
        ):

            def turn(command):
                reply = request(suite, row, 'POST', path + '/run', {'message': json.dumps(command)})
                require(reply['status'] == 'completed', 'State probe run failed')
                observed = json.loads(reply['reply'])
                row.setdefault('scenario_runs', []).append(
                    {
                        'run_id': observed.pop('run_id'),
                        'conversation_id': reply['session_id'],
                        'expected_status': 'completed',
                        'after_id': row['after_id'],
                    }
                )
                return observed

            first, second = uuid4().hex, uuid4().hex
            try:
                for label, value, previous in (('insert', first, None), ('overwrite', second, first)):
                    observed = turn({'op': 'set', 'value': value})
                    expected = {
                        'value': previous,
                        'snapshot': previous,
                        'keys': ['probe.value'] if previous else [],
                        'success': True,
                    }
                    check(row, 'state_' + label, observed == expected, f'Unexpected state at {label}: {observed}')
            finally:

                def delete_key():
                    observed = turn({'op': 'delete'})
                    require(
                        observed == {'value': second, 'snapshot': second, 'keys': ['probe.value'], 'success': True},
                        'Delete did not observe the overwritten value',
                    )

                cleanup(suite, row, 'state_delete', delete_key)
            check(
                row,
                'state_absent',
                turn({'op': 'read'}) == {'value': None, 'snapshot': None, 'keys': []},
                'Deleted key remains visible',
            )
    finally:
        cleanup(suite, row, 'runner_cleanup', uninstall)


def onebot_image_refresh(suite, row):
    from websockets.sync.client import connect

    token, marker = secrets.token_hex(24), uuid4().hex
    peer = OneBotSandboxPeer(12000001)
    body = {
        'name': unique_name(),
        'adapter': 'onebot-v11',
        'enable': True,
        'description': 'Image monitoring fixture',
        'adapter_config': {'connection_mode': 'reverse_ws', 'access-token': token, 'self_id': str(peer.self_id)},
        'event_bindings': [
            {'id': 'discard', 'event_pattern': 'message.received', 'target_type': 'discard', 'enabled': True}
        ],
    }
    original = 'https://multimedia.nt.qq.com.cn/download?appid=1406&fileid=' + marker + '&rkey=old'
    renewed = original.removesuffix('old') + 'renewed'
    suite.secrets.append(token)
    with owned_resource(
        suite, row, '/api/v1/platform/bots', body, item_key='bot', list_key='bots', record_absence=True
    ) as (_, uid):
        uri = _onebot_ws_uri(suite.variables['core_base_url'], uid)
        headers = {'Authorization': 'Bearer ' + token, 'X-Self-ID': str(peer.self_id), 'X-Client-Role': 'Universal'}
        event = peer.build_message_event('private', marker)
        # Quoted images are resolved by OneBot and never fetched by the bot's inbound image logger.
        event['message'].append({'type': 'reply', 'data': {'id': '83'}})
        deadline = time.monotonic() + suite.timeout(30)

        def read_message():
            while time.monotonic() < deadline:
                data = request(suite, row, 'GET', '/api/v1/monitoring/messages?botId=' + uid)
                for message in data['messages']:
                    if message['bot_id'] == uid and marker in message['message_content']:
                        return json.loads(message['message_content'])
                time.sleep(0.2)
            raise TimeoutError('OneBot image did not reach monitoring')

        with connect(uri, proxy=None, open_timeout=10, additional_headers=headers) as ws, ThreadPoolExecutor(1) as pool:
            ws.send(json.dumps(event))
            future = pool.submit(read_message)
            actions = []
            while not future.done():
                try:
                    frame = json.loads(ws.recv(timeout=0.2))
                except TimeoutError:
                    continue
                action = frame['action']
                actions.append(action)
                if action == 'get_msg' and int(frame['params']['message_id']) == 83:
                    data = {
                        'message_id': 83,
                        'user_id': peer.user_id,
                        'message': [{'type': 'image', 'data': {'file': marker, 'url': original}}],
                    }
                elif action == 'get_version_info':
                    data = {'app_name': 'NapCat.Onebot'}
                elif action == 'nc_get_rkey':
                    data = [{'type': 10, 'time': int(time.time()), 'ttl': 300, 'rkey': 'renewed'}]
                else:
                    ws.send(json.dumps({**peer.handle_action(frame), 'echo': frame['echo']}))
                    continue
                ws.send(json.dumps({'status': 'ok', 'retcode': 0, 'data': data, 'echo': frame['echo']}))
            content = future.result()
            check(
                row,
                'peer_renewal',
                'get_version_info' in actions and actions.count('nc_get_rkey') == 1,
                'Peer did not renew the image key',
            )
            check(
                row,
                'monitoring_image',
                any(
                    image.get('url') == renewed and image.get('image_id') == marker
                    for quote in content
                    if quote.get('type') == 'Quote'
                    for image in quote['origin']
                ),
                'Monitoring did not return the renewed URL',
            )


CASES = {
    'knowledge_migration': knowledge_migration,
    'pipeline_migration': pipeline_migration,
    'runner_state': runner_state,
    'onebot_image_refresh': onebot_image_refresh,
}
