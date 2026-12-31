"""Full-stack black-box E2E tests for EBA Workflows against a real LangBot process.

Covers:
1. Workflow CRUD, copy, draft test run, node-type capabilities, and RBAC secret redaction.
2. Live OneBot v11 reverse WebSocket message routing, message policy (rate-limit + long-text),
   monitoring execution traces, and referenced-workflow delete protection.
3. Multi-start platform events (`group.member_joined`, `friend.*`), live friend-request approval,
   and simulated test-run mocking without side effects.
4. Command (`/weather`, alias `/tq`, usage, `/help`, user memory) and Webhook triggers.
5. Workflow <-> Scheduled Tasks bridge: automatic schedule projection, manual trigger via
   `SchedulerEngine` -> `WorkflowScheduledExecutor` -> OneBot delivery, standalone bot-less
   scheduled workflows, and disable/re-enable/delete archive reconciliation.
6. Code node Box sandbox availability and real Docker Box execution when enabled.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
from typing import Any

import httpx
import pytest
from websockets.asyncio.client import connect
import yaml

from langbot.pkg.api.authz import Permission
from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories
from tests.e2e.utils.process_manager import LangBotProcess, find_project_root
from tests.unit_tests.platform.onebot_mock import OneBotMock


pytestmark = pytest.mark.e2e

WORKFLOWS = '/api/v1/workflows'
SCHEDULES = '/api/v1/schedules'
SEND_ACTIONS = ('send_msg', 'send_private_msg', 'send_group_msg')


def _data(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['code'] == 0, payload
    return payload['data']


def _bootstrap_workspace(client: httpx.Client, email: str) -> dict[str, Any]:
    creds = {'user': email, 'password': secrets.token_urlsafe(24)}
    state = _data(client.get('/api/v1/user/init'))
    if not state['initialized']:
        _data(client.post('/api/v1/user/init', json=creds))
    token = _data(client.post('/api/v1/user/auth', json=creds))['token']
    account_headers = {'Authorization': f'Bearer {token}'}
    bootstrap = _data(client.get('/api/v1/workspaces/bootstrap', headers=account_headers))
    workspace_uuid = bootstrap['workspaces'][0]['workspace']['uuid']
    owner_headers = {**account_headers, 'X-Workspace-Id': workspace_uuid}
    _data(client.post('/api/v1/system/wizard/completed', headers=owner_headers, json={'status': 'skipped'}))

    readonly_key = _data(
        client.post(
            '/api/v1/apikeys',
            headers=owner_headers,
            json={
                'name': 'workflow-e2e-readonly',
                'scopes': [Permission.WORKSPACE_VIEW.value, Permission.RESOURCE_VIEW.value],
            },
        )
    )['key']['key']
    return {
        'workspace_uuid': workspace_uuid,
        'owner_headers': owner_headers,
        'readonly_headers': {'X-API-Key': readonly_key},
    }


def _start_langbot(work_dir: Path, port: int, *, enable_box: bool = False) -> LangBotProcess:
    config_path = create_minimal_config(work_dir, port=port)
    create_test_directories(work_dir)
    if enable_box:
        config = yaml.safe_load(config_path.read_text(encoding='utf-8'))
        config['box']['enabled'] = True
        config['box']['backend'] = 'docker'
        config['box']['local']['image'] = os.environ.get('LANGBOT_TEST_WORKFLOW_BOX_IMAGE', 'python:3.12-alpine')
        config_path.write_text(yaml.safe_dump(config), encoding='utf-8')
    process = LangBotProcess(
        project_root=find_project_root(),
        work_dir=work_dir,
        port=port,
        timeout=180,
        collect_coverage=False,
    )
    assert process.start(), process.get_logs()
    return process


@pytest.fixture(scope='module')
def workflow_e2e_tmpdir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp('langbot_workflow_e2e')


@pytest.fixture(scope='module')
def workflow_e2e_port(unused_tcp_port_factory: pytest.FuncFixture) -> int:
    return unused_tcp_port_factory()


@pytest.fixture(scope='module')
def workflow_langbot_process(workflow_e2e_tmpdir: Path, workflow_e2e_port: int):
    process = _start_langbot(workflow_e2e_tmpdir, workflow_e2e_port, enable_box=False)
    try:
        yield process
    finally:
        process.stop()


@pytest.fixture(scope='module')
def workflow_base_url(workflow_langbot_process: LangBotProcess, workflow_e2e_port: int) -> str:
    return f'http://127.0.0.1:{workflow_e2e_port}'


@pytest.fixture(scope='module')
def workflow_http_client(workflow_base_url: str):
    with httpx.Client(base_url=workflow_base_url, timeout=30.0, trust_env=False) as client:
        yield client


@pytest.fixture(scope='module')
def workflow_auth(workflow_http_client: httpx.Client) -> dict[str, Any]:
    return _bootstrap_workspace(workflow_http_client, 'workflow-e2e@example.com')


def _node(ident: str, kind: str, **config: Any) -> dict[str, Any]:
    return {'id': ident, 'type': kind, 'name': ident, 'config': config}


def _echo_counter_graph() -> dict[str, Any]:
    return {
        'nodes': [
            _node('start', 'start'),
            _node('remember', 'remember', scope='user', items=[{'key': 'messages', 'op': 'increment', 'value': '1'}]),
            _node(
                'reply',
                'reply',
                content=[{'type': 'text', 'text': 'Echo {{ start.text }} ({{ memory.user.messages }})'}],
            ),
        ],
        'edges': [{'from': 'start', 'to': 'remember'}, {'from': 'remember', 'to': 'reply'}],
    }


def _code_graph() -> dict[str, Any]:
    return {
        'nodes': [
            _node('start', 'start'),
            _node(
                'code',
                'code',
                language='python',
                code="return {'length': len(inputs['text']), 'upper': inputs['text'].upper()}",
                inputs={'text': '{{start.text}}'},
                outputs=['length', 'upper'],
            ),
            _node('reply', 'reply', text='{{code.length}}:{{code.upper}}'),
        ],
        'edges': [{'from': 'start', 'to': 'code'}, {'from': 'code', 'to': 'reply'}],
    }


async def _wait_peer_text(
    peer: OneBotMock,
    expected: str,
    *,
    since: int = 0,
    actions: tuple[str, ...] = SEND_ACTIONS,
    timeout: float = 20.0,
) -> dict[str, Any]:
    async with asyncio.timeout(timeout):
        while True:
            for item in peer.requests[since:]:
                if item.get('action') in actions and expected in json.dumps(item.get('params', {}), ensure_ascii=False):
                    return item
            await asyncio.sleep(0.1)


async def _wait_recorded_reply(client: httpx.AsyncClient, bot: str, handled_by: str) -> None:
    """A wire reply precedes the final database write. Keep the socket open until that write commits."""
    async with asyncio.timeout(20):
        while True:
            rows = _data(await client.get('/api/v1/monitoring/messages', params={'botId': bot}))['messages']
            replies = [row for row in rows if row['role'] == 'assistant' and row['handled_by'] == handled_by]
            if replies:
                assert len(replies) == 1
                assert replies[0]['bot_id'] == bot and replies[0]['status'] == 'success'
                # The ingress event commits after the message. Disconnecting earlier
                # cancels that final write and can leave a "running" event behind.
                event_id = replies[0]['event_id']
                assert event_id
                event = _data(await client.get(f'/api/v1/monitoring/executions/event/{event_id}'))['row']
                if event['status'] != 'running':
                    assert event['event_id'] == event_id and event['status'] == 'completed'
                    return
            await asyncio.sleep(0.1)


@asynccontextmanager
async def _onebot_peer(base_url: str, bot_uuid: str, access_token: str, self_id: str):
    peer = OneBotMock()
    headers = {'Authorization': f'Bearer {access_token}', 'X-Self-ID': self_id, 'X-Client-Role': 'Universal'}
    ws_url = base_url.replace('http', 'ws', 1) + f'/bots/{bot_uuid}/onebot/v11/ws'
    async with connect(ws_url, additional_headers=headers) as socket:
        task = asyncio.create_task(peer.run(socket.send, socket.recv))
        try:
            await peer.ready.wait()
            yield peer
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _create_onebot_bot(
    client: httpx.Client,
    headers: dict[str, str],
    *,
    name: str,
    self_id: str,
    access_token: str,
    event_bindings: list[dict[str, Any]] | None = None,
) -> str:
    payload: dict[str, Any] = {
        'name': name,
        'adapter': 'onebot-v11',
        'enable': True,
        'adapter_config': {'connection_mode': 'reverse_ws', 'access-token': access_token, 'self_id': self_id},
    }
    if event_bindings is not None:
        payload['event_bindings'] = event_bindings
    return _data(client.post('/api/v1/platform/bots', headers=headers, json=payload))['uuid']


@pytest.fixture(scope='module')
def render_workspace(tmp_path_factory, unused_tcp_port_factory):
    port = unused_tcp_port_factory()
    process = _start_langbot(tmp_path_factory.mktemp('render-workspace'), port)
    base_url = f'http://127.0.0.1:{port}'
    try:
        with httpx.Client(base_url=base_url, timeout=30, trust_env=False) as client:
            headers = _bootstrap_workspace(client, 'render-e2e@example.com')['owner_headers']
            endpoint = '/api/v1/workspaces/current/services/render'
            _data(
                client.put(
                    endpoint,
                    headers=headers,
                    json={'services': {'render': {'provider': 'custom', 'url': os.environ['LANGBOT_TEST_RENDER_URL']}}},
                )
            )
            assert _data(client.post(endpoint + '/test', headers=headers))['ok']
            yield client, base_url, headers
    finally:
        process.stop()


@pytest.mark.skipif(not os.getenv('LANGBOT_TEST_RENDER_URL'), reason='needs a local renderer')
@pytest.mark.parametrize('convert_node', [False, True], ids=['bot-policy', 'workflow-convert'])
@pytest.mark.parametrize('fixed_height', [False, True], ids=['normal', 'fixed-height'])
def test_renderer_onebot_image(render_workspace, convert_node, tmp_path, fixed_height):
    import base64
    from io import BytesIO
    from PIL import Image

    client, workflow_base_url, headers = render_workspace
    nodes = [_node('start', 'start')]
    template = '<main style="height:12000px">{{ content }}</main>' if fixed_height else '<main>{{ content }}</main>'
    if convert_node:
        nodes += [
            _node('card', 'convert', mode='html', input='<p>Workflow QA</p>', template=template),
            _node('reply', 'reply', content=[{'type': 'image', 'ref': '{{ card.image }}'}]),
        ]
    else:
        nodes.append(_node('reply', 'reply', text='甲乙' if fixed_height else 'Message policy QA'))
    graph = {
        'nodes': nodes,
        'edges': [{'from': first['id'], 'to': second['id']} for first, second in zip(nodes, nodes[1:])],
    }
    flow = _data(client.post(WORKFLOWS, headers=headers, json={'name': 'Render QA', 'graph': graph}))
    assert not flow['issues'], flow['issues']
    policy = (
        {}
        if convert_node
        else {
            'output': {
                'message-conversion': {
                    'strategy': 'html',
                    'template': template,
                }
            }
        }
    )
    token = secrets.token_urlsafe(24)
    bot = _create_onebot_bot(
        client,
        headers,
        name='Render QA',
        self_id='42',
        access_token=token,
        event_bindings=[
            {
                'id': 'render',
                'event_pattern': 'message.received',
                'target_type': 'workflow',
                'target_uuid': flow['workflow']['uuid'],
                'enabled': True,
                'priority': 0,
                'policy': policy,
            }
        ],
    )

    async def drive():
        async with _onebot_peer(workflow_base_url, bot, token, '42') as peer:
            await peer.emit(peer.message('private', 'friend'))
            async with (
                httpx.AsyncClient(base_url=workflow_base_url, headers=headers, trust_env=False) as observer,
                asyncio.timeout(60),
            ):
                while True:
                    executions = _data(await observer.get(f'{WORKFLOWS}/{flow["workflow"]["uuid"]}/executions'))
                    if any(row['status'] == 'completed' for row in executions['executions']):
                        break
                    await asyncio.sleep(0.1)
                await _wait_recorded_reply(observer, bot, f'workflow:{flow["workflow"]["uuid"]}')
            if fixed_height and convert_node:
                item = await _wait_peer_text(peer, '<p>Workflow QA</p>', timeout=60)
                assert any(
                    part['type'] == 'text' and part['data']['text'] == '<p>Workflow QA</p>'
                    for part in item['params']['message']
                )
                return
            item = await _wait_peer_text(peer, '' if fixed_height else 'base64://', timeout=60)
            parts = item['params']['message']
            if fixed_height and any(part['type'] == 'text' for part in parts):
                assert [part['data']['text'] for part in parts if part['type'] == 'text'] == ['甲乙']
                return
            data = next(part['data']['file'] for part in parts if part['type'] == 'image')
            raw = base64.b64decode(data.removeprefix('base64://'))
            with Image.open(BytesIO(raw)) as picture:
                assert picture.width == (800 if fixed_height else 1600)
                if fixed_height:
                    from PIL import ImageChops

                    gray = picture.convert('L')
                    first = gray.crop((20, 30, 52, 90))
                    second = gray.crop((52, 30, 84, 90))
                    assert first.getextrema()[0] < 255 and second.getextrema()[0] < 255
                    assert ImageChops.difference(first, second).getbbox()
            (tmp_path / 'reply.png').write_bytes(raw)

    try:
        asyncio.run(drive())
    finally:
        _data(client.delete(f'/api/v1/platform/bots/{bot}', headers=headers))
        _data(client.delete(f'{WORKFLOWS}/{flow["workflow"]["uuid"]}', headers=headers))


def _wait_schedule_terminal_run(
    client: httpx.Client,
    headers: dict[str, str],
    schedule_uuid: str,
    run_uuid: str,
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        runs = _data(client.get(f'{SCHEDULES}/{schedule_uuid}/runs', headers=headers))['runs']
        for run in runs:
            if run['uuid'] == run_uuid and run['status'] in {
                'completed',
                'failed',
                'skipped',
                'cancelled',
                'interrupted',
            }:
                assert run['finished_at'], run
                return run
        assert time.monotonic() < deadline, (schedule_uuid, run_uuid, runs)
        time.sleep(0.2)


def test_workflow_crud_copy_test_and_rbac(workflow_http_client: httpx.Client, workflow_auth: dict[str, Any]):
    client = workflow_http_client
    owner = workflow_auth['owner_headers']
    readonly = workflow_auth['readonly_headers']

    node_types = _data(client.get(f'{WORKFLOWS}/_/node-types', headers=owner))['node_types']
    code_type = next(item for item in node_types if item['type'] == 'code')
    assert code_type['available'] is False and code_type['reason'] == 'box_unavailable', code_type

    created_code = _data(client.post(WORKFLOWS, headers=owner, json={'name': 'Code needs box', 'graph': _code_graph()}))
    assert any(issue['code'] == 'box_unavailable' for issue in created_code['issues']), created_code
    _data(client.delete(f'{WORKFLOWS}/{created_code["workflow"]["uuid"]}', headers=owner))

    graph = _echo_counter_graph()
    created = _data(
        client.post(
            WORKFLOWS,
            headers=owner,
            json={
                'name': 'CRUD RBAC workflow',
                'graph': graph,
                'triggers': [{'type': 'webhook', 'bot_uuid': '00000000-0000-4000-8000-000000000099'}],
            },
        )
    )
    assert created['issues'] == [], created
    workflow_uuid = created['workflow']['uuid']
    secret = created['workflow']['triggers'][0]['secret']
    assert secret and len(secret) >= 16, created

    try:
        test_run = _data(
            client.post(
                f'{WORKFLOWS}/{workflow_uuid}/test',
                headers=owner,
                json={'text': 'manual', 'graph': graph, 'session_type': 'person'},
            )
        )
        assert test_run['status'] == 'completed', test_run
        assert test_run['replies'] == ['Echo manual (1)'], test_run
        assert len(test_run['steps']) == 3, test_run

        _data(client.put(f'{WORKFLOWS}/{workflow_uuid}', headers=owner, json={'name': 'CRUD RBAC renamed'}))
        fetched = _data(client.get(f'{WORKFLOWS}/{workflow_uuid}', headers=owner))['workflow']
        assert fetched['name'] == 'CRUD RBAC renamed'

        copied = _data(client.post(f'{WORKFLOWS}/{workflow_uuid}/copy', headers=owner))['workflow']
        copied_uuid = copied['uuid']
        try:
            assert copied_uuid != workflow_uuid
            assert copied['triggers'][0]['secret'] != secret
        finally:
            _data(client.delete(f'{WORKFLOWS}/{copied_uuid}', headers=owner))

        # Read-only API key can read workflows, cannot mutate/test, and never sees raw webhook secrets.
        readonly_list = _data(client.get(WORKFLOWS, headers=readonly))['workflows']
        assert any(row['uuid'] == workflow_uuid for row in readonly_list)
        readonly_wf = _data(client.get(f'{WORKFLOWS}/{workflow_uuid}', headers=readonly))['workflow']
        assert secret not in json.dumps(readonly_wf), readonly_wf

        assert client.post(WORKFLOWS, headers=readonly, json={'name': 'denied', 'graph': graph}).status_code == 403
        assert client.put(f'{WORKFLOWS}/{workflow_uuid}', headers=readonly, json={'name': 'denied'}).status_code == 403
        assert (
            client.post(f'{WORKFLOWS}/{workflow_uuid}/test', headers=readonly, json={'text': 'hi'}).status_code == 403
        )
        assert client.delete(f'{WORKFLOWS}/{workflow_uuid}', headers=readonly).status_code == 403
    finally:
        _data(client.delete(f'{WORKFLOWS}/{workflow_uuid}', headers=owner))


def test_workflow_version_is_scoped_to_its_workflow_and_survives_edits(workflow_http_client, workflow_auth):
    client = workflow_http_client
    owner = workflow_auth['owner_headers']
    paths = []
    try:
        for destination in ('North', 'South'):
            graph = _echo_counter_graph()
            graph['nodes'][-1]['config']['content'][0]['text'] = destination
            payload = {'name': destination, 'graph': graph}
            workflow = _data(client.post(WORKFLOWS, headers=owner, json=payload))['workflow']
            paths.append(f'{WORKFLOWS}/{workflow["uuid"]}')

        _data(client.put(paths[0], headers=owner, json={'name': 'Moved', 'graph': _echo_counter_graph()}))
        for path, destination in zip(paths, ('North', 'South'), strict=True):
            saved = _data(client.get(f'{path}/versions/1', headers=owner))['version']
            assert (saved['version'], saved['name']) == (1, destination)
            assert saved['graph']['nodes'][-1]['config']['content'][0]['text'] == destination
        latest = _data(client.get(f'{paths[0]}/versions/2', headers=owner))['version']
        assert latest['name'] == 'Moved'
        # A single start with no trigger is stored as a message trigger.
        expected = _echo_counter_graph()
        expected['nodes'][0]['config'] = {'type': 'message'}
        assert latest['graph'] == expected
    finally:
        for path in paths:
            _data(client.delete(path, headers=owner))


def test_workflow_table_detail_tracks_row_count_after_each_write(workflow_http_client, workflow_auth):
    client = workflow_http_client
    owner = workflow_auth['owner_headers']
    tables = f'{WORKFLOWS}/_/tables'
    columns = [{'key': 'team', 'label': 'Team', 'type': 'text'}]
    created = _data(client.post(tables, headers=owner, json={'name': 'Roster', 'columns': columns}))['table']
    path = f'{tables}/{created["uuid"]}'

    def count():
        table = _data(client.get(path, headers=owner))['table']
        assert table['uuid'] == created['uuid']
        assert table['columns'] == columns
        return table['row_count']

    try:
        assert count() == 0
        ids = []
        for team in ('North', 'South'):
            row = _data(client.post(f'{path}/rows/add', headers=owner, json={'values': {'team': team}}))['row']
            ids.append(row['id'])
            assert count() == len(ids)
        _data(client.post(f'{path}/rows/delete', headers=owner, json={'row_id': ids[0]}))
        assert count() == 1
        remaining = _data(client.post(f'{path}/rows/query', headers=owner, json={}))['rows']
        assert [(row['id'], row['values']) for row in remaining] == [(ids[1], {'team': 'South'})]
    finally:
        _data(client.delete(path, headers=owner))


async def _wait_workflow_ingress(client, owner, row, deadline):
    """A workflow can finish before its conversation and final ingress route commit."""
    while time.monotonic() < deadline:
        trace = _data(await client.get(f'/api/v1/monitoring/executions/{row["source"]}/{row["id"]}', headers=owner))
        if row['source'] == 'workflow':
            assert [step['node_id'] for step in trace['steps']] == ['start', 'remember', 'reply'], trace
            roots = [item for item in trace['pages']['related']['items'] if item['source'] == 'pipeline']
            if roots:
                (row,) = roots
                continue
        else:
            # The pipeline input page also includes a message. Match only its ingress event.
            (event,) = [item for item in trace['pages']['inputs']['items'] if item['id'] == trace['row']['event_id']]
            metadata = event['metadata']
            if metadata['status'] != 'running' and 'routes' in metadata:
                return metadata
        await asyncio.sleep(0.1)
    pytest.fail(f'Missing conversation or final ingress route for {row["source"]}/{row["id"]}')


def test_workflow_onebot_message_policy_monitoring_and_delete_guard(
    workflow_http_client: httpx.Client,
    workflow_base_url: str,
    workflow_auth: dict[str, Any],
):
    client = workflow_http_client
    owner = workflow_auth['owner_headers']
    token = secrets.token_urlsafe(24)

    created = _data(
        client.post(WORKFLOWS, headers=owner, json={'name': 'OneBot policy flow', 'graph': _echo_counter_graph()})
    )
    assert created['issues'] == [], created
    workflow_uuid = created['workflow']['uuid']
    bot_uuid = _create_onebot_bot(
        client,
        owner,
        name='Workflow policy bot',
        self_id='42',
        access_token=token,
        event_bindings=[
            {
                'id': 'workflow-route',
                'event_pattern': 'message.received',
                'target_type': 'workflow',
                'target_uuid': workflow_uuid,
                'enabled': True,
                'priority': 0,
                'policy': {
                    'trigger': {'group-respond-rules': {'enabled': False}},
                    'safety': {
                        'rate-limit': {
                            'enabled': True,
                            'limitation': 1,
                            'window-length': 60,
                            'strategy': 'drop',
                        }
                    },
                    'output': {'long-text-processing': {'threshold': 16, 'strategy': 'forward'}},
                },
            }
        ],
    )

    try:

        async def _drive():
            async with (
                _onebot_peer(workflow_base_url, bot_uuid, token, '42') as peer,
                httpx.AsyncClient(base_url=workflow_base_url, timeout=30.0, trust_env=False) as aclient,
            ):
                await peer.emit(peer.message('private', 'friend'))
                await _wait_peer_text(peer, 'Echo hello (1)', actions=('send_msg', 'send_private_msg'))

                # Second private message within the 60s window is dropped by rate-limit.
                await peer.emit(peer.message('private', 'friend') | {'message_id': 10})
                # Long group message passes through long-text policy and is delivered to the workflow.
                group_msg = peer.message(
                    'group', 'normal', [{'type': 'text', 'data': {'text': 'a longer message for the group'}}]
                )
                await peer.emit(group_msg | {'message_id': 11})
                await _wait_peer_text(peer, 'a longer message for the group', actions=('send_msg', 'send_group_msg'))

                # Keep the OneBot socket open until the server receives the echo and persists
                # both workflow execution records and monitoring traces.
                deadline = time.monotonic() + 20.0
                completed: list[dict[str, Any]] = []
                while time.monotonic() < deadline:
                    rows = _data(await aclient.get(f'{WORKFLOWS}/{workflow_uuid}/executions', headers=owner))[
                        'executions'
                    ]
                    completed = [row for row in rows if row['status'] == 'completed']
                    if len(completed) >= 2:
                        break
                    await asyncio.sleep(0.1)
                assert len(completed) >= 2, completed

                detail = _data(
                    await aclient.get(f'{WORKFLOWS}/{workflow_uuid}/executions/{completed[0]["uuid"]}', headers=owner)
                )
                assert [step['node_id'] for step in detail['execution']['steps']] == ['start', 'remember', 'reply'], (
                    detail
                )

                delivered: list[dict[str, Any]] = []
                dropped: list[dict[str, Any]] = []
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    page = _data(
                        await aclient.get(
                            f'/api/v1/monitoring/executions?botId={bot_uuid}&summary=false',
                            headers=owner,
                        )
                    )
                    delivered = [
                        row
                        for row in page['items']
                        if row['source'] == 'workflow' and row['target_id'] == workflow_uuid
                    ]
                    assert not any(row.get('handled_by') == f'workflow:{workflow_uuid}' for row in page['items'])
                    dropped = [row for row in page['items'] if row.get('handling') == 'policy']
                    if len(delivered) >= 2 and dropped:
                        break
                    await asyncio.sleep(0.1)
                assert len(delivered) >= 2 and dropped, (delivered, dropped)

                assert len(delivered) == 2 and len(dropped) == 1
                assert {row['session_id'] for row in delivered} == {'person_10001', 'group_20001'}
                for row in delivered:
                    metadata = await _wait_workflow_ingress(aclient, owner, row, deadline)
                    assert metadata['status'] == 'completed', metadata
                    assert metadata['routes'][0]['status'] == 'delivered', metadata
                    if row['session_id'] == 'group_20001':
                        assert any(
                            action['kind'] == 'long_text' and action['strategy'] == 'forward'
                            for decision in metadata['policy_events']
                            if decision['type'] == 'output'
                            for action in decision['actions']
                        ), metadata

                assert dropped[0]['session_id'] == 'person_10001' and dropped[0]['policy_item'] == 'rate-limit'
                blocked = await _wait_workflow_ingress(aclient, owner, dropped[0], deadline)
                assert blocked['status'] == 'ignored', blocked
                assert blocked['routes'][0]['failure_code'] == 'message_policy', blocked

        asyncio.run(_drive())

        # Referenced workflow cannot be deleted while still bound to a bot.
        blocked = client.delete(f'{WORKFLOWS}/{workflow_uuid}', headers=owner)
        assert blocked.status_code == 400, blocked.text
    finally:
        _data(client.delete(f'/api/v1/platform/bots/{bot_uuid}', headers=owner))
        _data(client.delete(f'{WORKFLOWS}/{workflow_uuid}', headers=owner))


def test_workflow_platform_events_and_friend_action(
    workflow_http_client: httpx.Client,
    workflow_base_url: str,
    workflow_auth: dict[str, Any],
):
    client = workflow_http_client
    owner = workflow_auth['owner_headers']
    token = secrets.token_urlsafe(24)

    graph = {
        'nodes': [
            _node('joined', 'start', type='event', events=['group.member_joined']),
            _node('friend', 'start', type='event', events=['friend.*']),
            _node('random', 'random', mode='seeded_pick', items=['welcome'], seed='{{joined.event.member.id}}'),
            _node('greet', 'reply', text='{{random.value}} {{joined.event.member.id}}'),
            _node(
                'accept',
                'platform',
                action='event_respond_friend_request',
                params={'approve': True, 'remark': 'from workflow'},
            ),
            _node('hi', 'reply', text='hi {{friend.event.user.id}} ({{trigger.event_type}}: {{friend.event.message}})'),
        ],
        'edges': [
            {'from': 'joined', 'to': 'random'},
            {'from': 'random', 'to': 'greet'},
            {'from': 'friend', 'to': 'accept'},
            {'from': 'accept', 'to': 'hi'},
        ],
    }
    created = _data(client.post(WORKFLOWS, headers=owner, json={'name': 'Platform events flow', 'graph': graph}))
    assert created['issues'] == [], created
    workflow_uuid = created['workflow']['uuid']
    listed = _data(client.get(WORKFLOWS, headers=owner))['workflows']
    assert next(row for row in listed if row['uuid'] == workflow_uuid)['event_patterns'] == [
        'group.member_joined',
        'friend.*',
    ]

    bot_uuid = _create_onebot_bot(
        client,
        owner,
        name='Workflow events bot',
        self_id='44',
        access_token=token,
        event_bindings=[
            {
                'id': 'joined',
                'event_pattern': 'group.member_joined',
                'target_type': 'workflow',
                'target_uuid': workflow_uuid,
            },
            {'id': 'friends', 'event_pattern': 'friend.*', 'target_type': 'workflow', 'target_uuid': workflow_uuid},
        ],
    )

    try:

        async def _drive():
            async with _onebot_peer(workflow_base_url, bot_uuid, token, '44') as peer:
                await peer.emit(
                    {
                        'self_id': 44,
                        'post_type': 'notice',
                        'notice_type': 'group_increase',
                        'sub_type': 'approve',
                        'group_id': 20001,
                        'user_id': 10001,
                        'operator_id': 10002,
                    }
                )
                await _wait_peer_text(peer, 'welcome 10001', actions=('send_group_msg', 'send_msg'))

                await peer.emit(
                    {
                        'self_id': 44,
                        'post_type': 'request',
                        'request_type': 'friend',
                        'user_id': 10003,
                        'comment': 'let me in',
                        'flag': 'flag-10003',
                    }
                )
                async with asyncio.timeout(20):
                    while not any(row['action'] == 'set_friend_add_request' for row in peer.requests):
                        await asyncio.sleep(0.1)
                approve = next(row for row in peer.requests if row['action'] == 'set_friend_add_request')
                assert approve['params'] == {'flag': 'flag-10003', 'approve': True, 'remark': 'from workflow'}, approve
                await _wait_peer_text(peer, 'hi 10003 (friend.request_received: let me in)')

                # Simulated test run mocks platform actions and emits no real OneBot request.
                async with httpx.AsyncClient(base_url=workflow_base_url, timeout=30.0, trust_env=False) as aclient:
                    sim = _data(
                        await aclient.post(
                            f'{WORKFLOWS}/{workflow_uuid}/test',
                            headers=owner,
                            json={
                                'text': '',
                                'event': {
                                    'type': 'friend.request_received',
                                    'data': {'request_id': 'sim-1', 'user': {'id': 'u-sim'}, 'message': 'simulated'},
                                },
                            },
                        )
                    )
                    assert sim['status'] == 'completed', sim
                    assert sim['replies'] == ['hi u-sim (friend.request_received: simulated)'], sim
                    platform_out = next(step for step in sim['steps'] if step['node_type'] == 'platform')['outputs']
                    assert platform_out['simulated'] is True, platform_out
                    assert platform_out['parameters']['request_id'] == 'sim-1', platform_out
                    assert sum(row['action'] == 'set_friend_add_request' for row in peer.requests) == 1

                    deadline = time.monotonic() + 20.0
                    event_execs: list[dict[str, Any]] = []
                    while time.monotonic() < deadline:
                        executions = _data(await aclient.get(f'{WORKFLOWS}/{workflow_uuid}/executions', headers=owner))[
                            'executions'
                        ]
                        event_execs = [
                            row for row in executions if row['status'] == 'completed' and row['trigger'] == 'event'
                        ]
                        if len(event_execs) >= 2:
                            break
                        await asyncio.sleep(0.1)
                    assert len(event_execs) >= 2, executions

        asyncio.run(_drive())
    finally:
        _data(client.delete(f'/api/v1/platform/bots/{bot_uuid}', headers=owner))
        _data(client.delete(f'{WORKFLOWS}/{workflow_uuid}', headers=owner))


def test_workflow_command_and_webhook_triggers(
    workflow_http_client: httpx.Client,
    workflow_base_url: str,
    workflow_auth: dict[str, Any],
):
    client = workflow_http_client
    owner = workflow_auth['owner_headers']
    token = secrets.token_urlsafe(24)
    bot_uuid = _create_onebot_bot(client, owner, name='Workflow trigger bot', self_id='43', access_token=token)
    created_workflows: list[str] = []

    try:
        cmd_wf = _data(
            client.post(
                WORKFLOWS,
                headers=owner,
                json={
                    'name': 'Weather command',
                    'triggers': [
                        {
                            'type': 'command',
                            'name': 'weather',
                            'aliases': ['tq'],
                            'args': [{'name': 'city', 'required': True}],
                            'description': 'Look up the weather',
                            'bots': 'all',
                        }
                    ],
                    'graph': {
                        'nodes': [
                            _node('start', 'start'),
                            _node(
                                'remember',
                                'remember',
                                scope='user',
                                items=[{'key': 'visits', 'op': 'increment', 'value': '1'}],
                            ),
                            _node('reply', 'reply', text='weather {{start.args.city}} #{{memory.user.visits}}'),
                        ],
                        'edges': [{'from': 'start', 'to': 'remember'}, {'from': 'remember', 'to': 'reply'}],
                    },
                },
            )
        )
        assert cmd_wf['issues'] == [], cmd_wf
        created_workflows.append(cmd_wf['workflow']['uuid'])

        hook_wf = _data(
            client.post(
                WORKFLOWS,
                headers=owner,
                json={
                    'name': 'Webhook push',
                    'triggers': [{'type': 'webhook', 'bot_uuid': bot_uuid}],
                    'graph': {
                        'nodes': [
                            _node('start', 'start'),
                            _node(
                                'send',
                                'send',
                                target_type='group',
                                target_id='20001',
                                text='hook {{start.payload.title}}',
                            ),
                        ],
                        'edges': [{'from': 'start', 'to': 'send'}],
                    },
                },
            )
        )
        assert hook_wf['issues'] == [], hook_wf
        hook_uuid = hook_wf['workflow']['uuid']
        created_workflows.append(hook_uuid)
        hook_secret = hook_wf['workflow']['triggers'][0]['secret']

        async def _drive():
            async with _onebot_peer(workflow_base_url, bot_uuid, token, '43') as peer:

                def private(text: str, msg_id: int) -> dict[str, Any]:
                    return peer.message('private', 'friend', [{'type': 'text', 'data': {'text': text}}]) | {
                        'message_id': msg_id,
                        'raw_message': text,
                        'self_id': 43,
                    }

                for msg_id, text, expected in (
                    (101, '/weather Beijing', 'weather Beijing #1'),
                    (102, '/tq Shanghai', 'weather Shanghai #2'),
                    (103, '/weather', 'Usage: /weather <city>'),
                    (104, '/help', '/weather <city> — Look up the weather'),
                ):
                    # The usage error also contains the command syntax shown in /help.
                    before = len(peer.requests)
                    await peer.emit(private(text, msg_id))
                    reply = await _wait_peer_text(
                        peer, expected, since=before, actions=('send_msg', 'send_private_msg')
                    )
                    assert reply['params']['user_id'] == peer.user['user_id']

                hook_path = f'{WORKFLOWS}/hooks/{bot_uuid}/{hook_uuid}'
                async with httpx.AsyncClient(
                    base_url=workflow_base_url, headers=owner, timeout=30.0, trust_env=False
                ) as observer:
                    await _wait_recorded_reply(observer, bot_uuid, 'command:help')
                async with httpx.AsyncClient(base_url=workflow_base_url, timeout=30.0, trust_env=False) as aclient:
                    assert (await aclient.post(f'{hook_path}/wrong-secret', json={'title': 'x'})).status_code == 404
                    before = len(peer.requests)
                    ok = _data(await aclient.post(f'{hook_path}/{hook_secret}', json={'title': 'Release 1.0'}))
                    assert ok['status'] == 'completed', ok
                    push = await _wait_peer_text(
                        peer, 'hook Release 1.0', since=before, actions=('send_group_msg', 'send_msg')
                    )
                    assert push['params']['group_id'] == 20001

        asyncio.run(_drive())
    finally:
        for wf_uuid in created_workflows:
            _data(client.delete(f'{WORKFLOWS}/{wf_uuid}', headers=owner))
        _data(client.delete(f'/api/v1/platform/bots/{bot_uuid}', headers=owner))


def test_workflow_schedule_trigger_bridge_e2e(
    workflow_http_client: httpx.Client,
    workflow_base_url: str,
    workflow_auth: dict[str, Any],
):
    client = workflow_http_client
    owner = workflow_auth['owner_headers']
    token = secrets.token_urlsafe(24)
    bot_uuid = _create_onebot_bot(client, owner, name='Workflow schedule bot', self_id='45', access_token=token)
    bot_wf_uuid: str | None = None
    standalone_wf_uuid: str | None = None

    try:
        bot_wf = _data(
            client.post(
                WORKFLOWS,
                headers=owner,
                json={
                    'name': 'Daily scheduled digest',
                    'timezone': 'Asia/Shanghai',
                    'triggers': [
                        {
                            'type': 'schedule',
                            'cron': '0 9 * * *',
                            'bot_uuid': bot_uuid,
                            'targets': [{'type': 'group', 'id': '20001'}],
                        }
                    ],
                    'graph': {
                        'nodes': [
                            _node('start', 'start'),
                            _node('reply', 'reply', text='tick {{start.target.id}}'),
                        ],
                        'edges': [{'from': 'start', 'to': 'reply'}],
                    },
                },
            )
        )
        assert bot_wf['issues'] == [], bot_wf
        bot_wf_uuid = bot_wf['workflow']['uuid']

        projected = _data(client.get(SCHEDULES, headers=owner, params={'owner_type': 'workflow'}))['schedules']
        sched = next((row for row in projected if row['owner_ref'] == bot_wf_uuid), None)
        assert sched is not None, projected
        assert sched['status'] == 'active'
        assert sched['schedule_type'] == 'cron'
        assert sched['cron_expression'] == '0 9 * * *'
        assert sched['timezone'] == 'Asia/Shanghai'
        assert sched['action_type'] == 'workflow'
        assert sched['action_spec']['workflow_uuid'] == bot_wf_uuid
        assert sched['action_spec']['bot_uuid'] == bot_uuid
        schedule_uuid = sched['uuid']

        async def _drive_scheduled_delivery():
            async with (
                _onebot_peer(workflow_base_url, bot_uuid, token, '45') as peer,
                httpx.AsyncClient(base_url=workflow_base_url, timeout=30.0, trust_env=False) as aclient,
            ):
                triggered = _data(await aclient.post(f'{SCHEDULES}/{schedule_uuid}/trigger', headers=owner))
                run_id = triggered['uuid']
                deadline = time.monotonic() + 30.0
                while True:
                    runs = _data(await aclient.get(f'{SCHEDULES}/{schedule_uuid}/runs', headers=owner))['runs']
                    matched = next(
                        (
                            item
                            for item in runs
                            if item['uuid'] == run_id
                            and item['status'] in {'completed', 'failed', 'skipped', 'cancelled', 'interrupted'}
                        ),
                        None,
                    )
                    if matched is not None:
                        assert matched['status'] == 'completed', (matched, triggered)
                        assert matched['finished_at'], matched
                        break
                    assert time.monotonic() < deadline, (schedule_uuid, run_id, runs)
                    await asyncio.sleep(0.2)
                await _wait_peer_text(peer, 'tick 20001', actions=('send_group_msg', 'send_msg'))

        asyncio.run(_drive_scheduled_delivery())

        wf_execs = _data(client.get(f'{WORKFLOWS}/{bot_wf_uuid}/executions', headers=owner))['executions']
        assert any(row['status'] == 'completed' and row['trigger'] == 'schedule' for row in wf_execs), wf_execs

        # Deleting the workflow archives its projected schedule.
        _data(client.delete(f'{WORKFLOWS}/{bot_wf_uuid}', headers=owner))
        bot_wf_uuid = None
        after_delete = _data(client.get(f'{SCHEDULES}/{schedule_uuid}', headers=owner))
        assert after_delete['status'] == 'archived', after_delete

        # Also verify `every` interval projection on workflow schedule trigger + standalone bot-less
        # workflow execution via a user-created scheduled task.
        interval_wf = _data(
            client.post(
                WORKFLOWS,
                headers=owner,
                json={
                    'name': 'Interval scheduled digest',
                    'triggers': [
                        {
                            'type': 'schedule',
                            'every': 15,
                            'bot_uuid': bot_uuid,
                            'targets': [{'type': 'group', 'id': '20001'}],
                        }
                    ],
                    'graph': {
                        'nodes': [
                            _node('start', 'start'),
                            _node('reply', 'reply', text='interval {{start.target.id}}'),
                        ],
                        'edges': [{'from': 'start', 'to': 'reply'}],
                    },
                },
            )
        )
        assert interval_wf['issues'] == [], interval_wf
        interval_wf_uuid = interval_wf['workflow']['uuid']
        try:
            projected = _data(client.get(SCHEDULES, headers=owner, params={'owner_type': 'workflow'}))['schedules']
            interval_sched = next((row for row in projected if row['owner_ref'] == interval_wf_uuid), None)
            assert interval_sched is not None, projected
            # "Every 15 minutes" keeps its minute-of-day grid in the workflow time zone.
            assert interval_sched['schedule_type'] == 'cron'
            assert interval_sched['cron_expression'] == '*/15 * * * *'
        finally:
            _data(client.delete(f'{WORKFLOWS}/{interval_wf_uuid}', headers=owner))

        # Standalone (bot-less) workflow executed directly through a `workflow` scheduled task.
        standalone = _data(
            client.post(
                WORKFLOWS,
                headers=owner,
                json={
                    'name': 'Standalone workflow action',
                    'graph': {
                        'nodes': [
                            _node('start', 'start'),
                            _node(
                                'remember',
                                'remember',
                                scope='workflow',
                                items=[{'key': 'runs', 'op': 'increment', 'value': '1'}],
                            ),
                            _node('reply', 'reply', text='standalone #{{memory.workflow.runs}}'),
                        ],
                        'edges': [{'from': 'start', 'to': 'remember'}, {'from': 'remember', 'to': 'reply'}],
                    },
                },
            )
        )
        assert standalone['issues'] == [], standalone
        standalone_wf_uuid = standalone['workflow']['uuid']

        standalone_sched = _data(
            client.post(
                SCHEDULES,
                headers=owner,
                json={
                    'name': 'Trigger standalone workflow',
                    'schedule_type': 'interval',
                    'interval_seconds': 3600,
                    'action_spec': {'type': 'workflow', 'workflow_uuid': standalone_wf_uuid},
                },
            )
        )
        try:
            run_id = _data(client.post(f'{SCHEDULES}/{standalone_sched["uuid"]}/trigger', headers=owner))['uuid']
            run = _wait_schedule_terminal_run(client, owner, standalone_sched['uuid'], run_id)
            assert run['status'] == 'completed', run

            standalone_execs = _data(client.get(f'{WORKFLOWS}/{standalone_wf_uuid}/executions', headers=owner))[
                'executions'
            ]
            assert any(row['status'] == 'completed' and row['trigger'] == 'schedule' for row in standalone_execs), (
                standalone_execs
            )
        finally:
            _data(client.delete(f'{SCHEDULES}/{standalone_sched["uuid"]}', headers=owner))
    finally:
        if bot_wf_uuid:
            _data(client.delete(f'{WORKFLOWS}/{bot_wf_uuid}', headers=owner))
        if standalone_wf_uuid:
            _data(client.delete(f'{WORKFLOWS}/{standalone_wf_uuid}', headers=owner))
        _data(client.delete(f'/api/v1/platform/bots/{bot_uuid}', headers=owner))


def _check_workflow_sandbox_handoff(client, owner):
    """The parent writes a file, the called workflow reads it without receiving its contents."""
    workflows = []
    schedules = []

    def save(name, graph):
        result = _data(client.post(WORKFLOWS, headers=owner, json={'name': name, 'graph': graph}))
        workflows.append(result['workflow']['uuid'])
        assert result['issues'] == [], result
        return workflows[-1]

    def schedule(workflow_uuid, name, group):
        result = _data(
            client.post(
                SCHEDULES,
                headers=owner,
                json={
                    'name': name,
                    'schedule_type': 'interval',
                    'interval_seconds': 3600,
                    'action_spec': {
                        'type': 'workflow',
                        'workflow_uuid': workflow_uuid,
                        'input_text': name,
                        'sandbox_group': group,
                    },
                },
            )
        )
        task = result['uuid']
        schedules.append(task)
        assert result['can_edit_sandbox_group'] is True
        run_id = _data(client.post(f'{SCHEDULES}/{task}/trigger', headers=owner))['uuid']
        run = _wait_schedule_terminal_run(client, owner, task, run_id)
        assert run['status'] == 'completed', run
        return json.loads(run['result_summary'])['output']

    try:
        reader = _code_graph()
        reader['nodes'][1]['config'].update(
            code='from pathlib import Path\nreturn {"content": Path("/workspace/marker").read_text()}',
            outputs=['content'],
        )
        reader['nodes'][2]['config']['text'] = '{{code.content}}'
        child = save('Read shared file', reader)
        writer = _code_graph()
        writer['share_sandbox'] = True
        writer['nodes'][1]['config'].update(
            code=(
                'from pathlib import Path\n'
                'path = Path("/workspace/marker")\n'
                'prior = path.read_text() if path.exists() else "fresh"\n'
                'path.write_text(prior + "/" + inputs["text"])\n'
                'return {"ok": True}'
            ),
            outputs=['ok'],
        )
        writer['nodes'][2] = _node('reply', 'call', target_type='workflow', target_uuid=child, text='read')
        parent = save('Write shared file', writer)
        for text in ('one', 'two'):
            run = _data(
                client.post(f'{WORKFLOWS}/{parent}/test', headers=owner, json={'text': text, 'session_id': 'same-chat'})
            )
            assert run['status'] == 'completed' and run['replies'] == [f'fresh/{text}'], run
            assert _data(client.get('/api/v1/box/sessions', headers=owner)) == []

        assert schedule(parent, 'first', 'reports') == 'fresh/first'
        writer['share_sandbox'] = False
        writer['nodes'][2] = _node('reply', 'handoff', target_type='workflow', target_uuid=child, text='read')
        forward = save('Hand off the file', writer)
        assert schedule(forward, 'next', 'reports') == 'fresh/first/next'
        assert schedule(forward, 'other', 'separate') == 'fresh/other'
    finally:
        for task in schedules:
            _data(client.delete(f'{SCHEDULES}/{task}', headers=owner))
        for workflow in reversed(workflows):
            _data(client.delete(f'{WORKFLOWS}/{workflow}', headers=owner))


def _stop_scheduled_boxes(work_dir: Path) -> None:
    """Reclaim reusable scheduled sandboxes after this temporary Core has stopped."""
    box = (work_dir / 'data' / 'box').resolve()
    for lock in box.glob('instance_*.lock'):
        instance = lock.stem
        query = [
            'docker',
            'ps',
            '--all',
            '--quiet',
            '--no-trunc',
            '--filter',
            'label=langbot.box=true',
            '--filter',
            f'label=langbot.box.instance_id={instance}',
        ]
        for container in subprocess.check_output(query, text=True, timeout=10).split():
            info = json.loads(subprocess.check_output(['docker', 'inspect', container], timeout=10))[0]
            mounts = [Path(m['Source']).resolve() for m in info['Mounts'] if m['Type'] == 'bind']
            if not (
                info['HostConfig']['AutoRemove']
                and '-scheduled-' in info['Config']['Labels'].get('langbot.session_id', '')
                and all(path.is_relative_to(box) for path in mounts)
                and any(instance in path.parts for path in mounts)
            ):
                pytest.fail('Refusing to stop a sandbox outside this test workspace')
            subprocess.run(['docker', 'stop', '--time', '3', container], check=True, timeout=15)
        assert not subprocess.check_output(query, text=True, timeout=10).strip(), 'Leaked workflow sandbox'


def test_workflow_box_code_node_e2e(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    unused_tcp_port_factory: pytest.FuncFixture,
    workflow_http_client: httpx.Client,
    workflow_auth: dict[str, Any],
):
    if os.environ.get('LANGBOT_TEST_WORKFLOW_BOX') != '1':
        # Without Docker opt-in, verify the disabled-Box path explicitly fails closed.
        owner = workflow_auth['owner_headers']
        created = _data(
            workflow_http_client.post(WORKFLOWS, headers=owner, json={'name': 'Code blocked', 'graph': _code_graph()})
        )
        wf_uuid = created['workflow']['uuid']
        try:
            assert any(issue['code'] == 'box_unavailable' for issue in created['issues']), created
            run = _data(workflow_http_client.post(f'{WORKFLOWS}/{wf_uuid}/test', headers=owner, json={'text': 'hello'}))
            assert run['status'] == 'failed', run
        finally:
            _data(workflow_http_client.delete(f'{WORKFLOWS}/{wf_uuid}', headers=owner))
        return

    work_dir = tmp_path_factory.mktemp('langbot_workflow_box_e2e')
    request.addfinalizer(lambda: _stop_scheduled_boxes(work_dir))
    port = unused_tcp_port_factory()
    process = _start_langbot(work_dir, port, enable_box=True)
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=45.0, trust_env=False) as client:
            auth = _bootstrap_workspace(client, 'workflow-box-e2e@example.com')
            owner = auth['owner_headers']

            node_types = _data(client.get(f'{WORKFLOWS}/_/node-types', headers=owner))['node_types']
            code_type = next(item for item in node_types if item['type'] == 'code')
            assert code_type['available'] is True, (code_type, process.get_logs())

            created = _data(
                client.post(WORKFLOWS, headers=owner, json={'name': 'Code with Docker Box', 'graph': _code_graph()})
            )
            assert created['issues'] == [], created
            wf_uuid = created['workflow']['uuid']
            bad_wf_uuid = None
            try:
                run = _data(client.post(f'{WORKFLOWS}/{wf_uuid}/test', headers=owner, json={'text': 'hello'}))
                assert run['status'] == 'completed', (run, process.get_logs())
                assert run['replies'] == ['5:HELLO'], run
                assert _data(client.get('/api/v1/box/sessions', headers=owner)) == []

                bad_graph = _code_graph()
                bad_graph['nodes'][1]['config']['code'] = 'return [1, 2]'
                bad_wf_uuid = _data(
                    client.post(WORKFLOWS, headers=owner, json={'name': 'Code invalid json', 'graph': bad_graph})
                )['workflow']['uuid']
                bad_run = _data(client.post(f'{WORKFLOWS}/{bad_wf_uuid}/test', headers=owner, json={'text': 'hello'}))
                assert bad_run['status'] == 'failed', bad_run
                assert 'Code must return a JSON object' in (bad_run.get('error') or ''), bad_run
                assert _data(client.get('/api/v1/box/sessions', headers=owner)) == []
                # A silent nonzero exit must survive the Docker -> workflow ->
                # HTTP boundary without disclosing the code's stdout.
                exit_graph = _code_graph()
                exit_graph['nodes'][1]['config']['code'] = "print('private-output')\nraise SystemExit(19)"
                exit_uuid = _data(
                    client.post(WORKFLOWS, headers=owner, json={'name': 'Code exit', 'graph': exit_graph})
                )['workflow']['uuid']
                try:
                    failed = _data(client.post(f'{WORKFLOWS}/{exit_uuid}/test', headers=owner, json={'text': 'hello'}))
                    assert failed['status'] == 'failed'
                    assert 'Box execution failed with exit code 19' in failed['error']
                    assert 'private-output' not in failed['error']
                    assert not failed['replies']
                    assert _data(client.get('/api/v1/box/sessions', headers=owner)) == []
                finally:
                    _data(client.delete(f'{WORKFLOWS}/{exit_uuid}', headers=owner))
                box_status = _data(client.get('/api/v1/box/status', headers=owner))
                assert box_status['available'] is True, box_status
                assert box_status['capacity']['used'] == 0, box_status
                _check_workflow_sandbox_handoff(client, owner)
            finally:
                if bad_wf_uuid:
                    _data(client.delete(f'{WORKFLOWS}/{bad_wf_uuid}', headers=owner))
                _data(client.delete(f'{WORKFLOWS}/{wf_uuid}', headers=owner))
    finally:
        process.stop()
