"""User-visible outcomes only. Run real Core, SDK, browser and loopback HTTP Bot."""

from collections import Counter
from contextlib import suppress
import os
import queue
import signal
import subprocess
import time
from xml.etree import ElementTree

import pytest

from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.external_runner_simulators import vendor_server
from tests.e2e.utils.http_bot import send_bot_text
from tests.e2e.utils.process_manager import find_project_root
from tests.e2e.utils.runner_runtime import (
    QA_RUNNER_ID,
    create_boundary_pipeline,
    free_port,
    qa_runner as qa_runner,
    runner_client as runner_client,
    runner_e2e_config_path as runner_e2e_config_path,
    runner_e2e_port as runner_e2e_port,
    runner_e2e_tmpdir as runner_e2e_tmpdir,
    runner_langbot_process as runner_langbot_process,
    runner_runtime_ports as runner_runtime_ports,
    runner_runtime_process as runner_runtime_process,
)

pytestmark = pytest.mark.daily_public


@pytest.mark.contract('browser_revoke')
def test_revocation_after_reload(qa_runner, tmp_path):  # noqa: F811
    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}
    api(client.post('/api/v1/system/wizard/completed', headers=headers, json={'status': 'skipped'}))
    path = '/api/v1/apikeys'
    ids = [
        api(client.post(path, headers=headers, json={'name': name + ' integration'}))['key']['id']
        for name in ('Keep', 'Remove')
    ]

    def statuses():
        keys = api(client.get(path, headers=headers))['keys']
        return {key['id']: key['status'] for key in keys if key['id'] in ids}

    assert len(set(ids)) == 2 and statuses() == dict.fromkeys(ids, 'active')
    report = tmp_path / 'browser.xml'
    browser = subprocess.Popen(
        [
            'node',
            'node_modules/@playwright/test/cli.js',
            'test',
            '--config=playwright.runner-runtime.config.ts',
            '--reporter=junit',
        ],
        cwd=find_project_root() / 'web',
        env={
            **os.environ,
            'LANGBOT_DAILY_PUBLIC': '1',
            'LANGBOT_RUNNER_API_URL': str(client.base_url).rstrip('/'),
            'LANGBOT_RUNNER_WEB_PORT': str(free_port()),
            'LANGBOT_RUNNER_TOKEN': token,
            'LANGBOT_RUNNER_BROWSER_OUTPUT': str(tmp_path / 'output'),
            'PLAYWRIGHT_JUNIT_OUTPUT_NAME': str(report),
        },
        start_new_session=True,
    )
    try:
        code = browser.wait(timeout=210)
    finally:
        with suppress(ProcessLookupError):
            os.killpg(browser.pid, signal.SIGTERM)
        try:
            browser.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(browser.pid, signal.SIGKILL)
            browser.wait(timeout=10)
    (case,) = ElementTree.parse(report).findall('.//testcase')
    assert case.attrib['name'] == 'revoke one integration and reload the remaining active key'
    for tag in ('failure', 'error', 'skipped'):
        error = case.find(tag)
        assert error is None, (error.text or tag).replace(token, '[redacted]')[:1400]
    assert code == 0
    assert statuses() == {ids[0]: 'active', ids[1]: 'revoked'}


@pytest.mark.parametrize(
    ('scope', 'delivery'),
    [
        pytest.param(scope, delivery, marks=pytest.mark.contract(f'copy_{scope}_{delivery}'))
        for scope in ('person', 'group', 'member')
        for delivery in ('sync', 'callback')
    ],
)
def test_copy_edit_and_restore(qa_runner, scope, delivery):  # noqa: F811
    client, token = qa_runner
    headers = {'Authorization': f'Bearer {token}'}
    source = create_boundary_pipeline(client, token)
    base = '/api/v1/pipelines/'
    original = f'initial {scope} {delivery}'

    def edit(target, prefix):
        config = api(client.get(base + target, headers=headers))['pipeline']['config']
        if target == source and scope != 'person':
            config['ai']['runner']['group-context'] = scope
        config['ai']['runner_config'][QA_RUNNER_ID]['prefix'] = prefix
        api(client.put(base + target, headers=headers, json={'config': config}))

    edit(source, original)
    copy = api(client.post(base + source + '/copy', headers=headers, json={}))['uuid']
    assert source != copy

    with vendor_server() as (url, receiver):

        def bind(target):
            return api(
                client.post(
                    '/api/v1/platform/bots',
                    headers=headers,
                    json={
                        'name': f'{scope}-{delivery}-{target}',
                        'adapter': 'http_bot',
                        'enable': True,
                        'adapter_config': {
                            'callback_url': url + '/callback/' + target,
                            'signature_required': True,
                            'inbound_secret': 'fixture-signature',
                            'callback_timeout': 3,
                        },
                        'message_policy': {'trigger': {'group-respond-rules': {'enabled': False}}},
                        'event_bindings': [
                            {
                                'id': 'message',
                                'event_pattern': 'message.received',
                                'target_type': 'pipeline',
                                'target_uuid': target,
                            }
                        ],
                    },
                )
            )['uuid']

        bots = {target: bind(target) for target in (source, copy)}
        session = 'shared-session'
        received = set()

        sessions = {source: Counter(), copy: Counter()}

        def check(target, text, expected, member='member-a'):
            # Monitoring always keeps the actor. The Runner receives a shared
            # group session only when the pipeline explicitly selects it.
            actor = f'person_{session}' if scope == 'person' else f'groupmember_{len(session)}_{session}_{member}'
            context = f'group_{session}' if scope == 'group' else actor
            sessions[target][actor] += 1
            text = 'scope probe ' + text
            result = send_bot_text(
                client,
                bots[target],
                text,
                secret='fixture-signature',
                session_id=session,
                session_type='person' if scope == 'person' else 'group',
                sender={'id': member},
                sync=delivery == 'sync',
            )
            if delivery == 'callback':
                deadline = time.monotonic() + 20
                while True:
                    path, message = receiver.callbacks.get(timeout=max(0, deadline - time.monotonic()))
                    assert path == '/callback/' + target
                    assert message['reply_to'] == result['accepted_message_id']
                    assert message['session_id'] == session
                    if message['is_final']:
                        result = message
                        break
            assert result['reply_to'] not in received
            received.add(result['reply_to'])
            assert [(part['type'], part.get('text')) for part in result['message']] == [
                ('Plain', f'{expected}: {text} [{context}]')
            ]

        check(copy, 'before', original)
        edit(copy, 'daily change')
        check(copy, 'after', 'daily change', 'member-b')
        check(source, 'control', original)
        edit(copy, original)
        check(copy, 'restored', original)
        check(source, 'final control', original, 'member-b')
        # Identical text can still land in the wrong conversation. Wait for the
        # public history of both bots before checking for extra deliveries.
        for target, count in ((source, 2), (copy, 3)):
            deadline = time.monotonic() + 10
            bot = bots[target]
            while True:
                messages = api(client.get('/api/v1/monitoring/messages', headers=headers, params={'botId': bot}))[
                    'messages'
                ]
                answers = [m for m in messages if m['role'] == 'assistant']
                if len(answers) >= count and all(m['status'] == 'success' for m in answers):
                    break
                assert time.monotonic() < deadline, [(m['session_id'], m['status']) for m in answers]
                time.sleep(0.1)
            assert len(answers) == count
            assert {(m['bot_id'], m['pipeline_id']) for m in answers} == {(bot, target)}
            assert Counter(m['session_id'] for m in answers) == sessions[target]
        with pytest.raises(queue.Empty):
            receiver.callbacks.get(timeout=0.5)
    assert receiver.callbacks.empty()
