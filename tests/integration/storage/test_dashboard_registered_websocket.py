"""Exercise the dashboard router and the adapter selected by the built-in manifest."""

# ruff: noqa: F811
import asyncio
import base64
import io
import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from quart.datastructures import FileStorage
import yaml
from langbot_plugin.api.entities.builtin.platform import events, message

from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.api.http.controller.groups.pipelines.websocket_chat import WebSocketChatRouterGroup
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.core.app import Application
from langbot.pkg.discover.engine import Component
from langbot.pkg.platform.botmgr import PlatformManager
from tests.integration.storage.test_artifact_management import _pins, _system
from tests.integration.storage.test_artifact_run_outputs import _start_run, _end_run
from tests.integration.storage.artifact_helpers import (
    _expire,
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.integration.storage.test_input_artifact_actions import input_actions, _count  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
PATH = '/api/v1/pipelines/test-dashboard/ws'
BODY = b'websocket document\x00\xff'


@pytest.fixture
async def dashboard(artifact_replicas):
    case = artifact_replicas
    client, app = case.a.client, Application()
    vars(app).update(vars(case.a.app))
    app.monitoring_service = MonitoringService(app)
    app.pipeline_service = SimpleNamespace(get_pipeline=AsyncMock(return_value={'uuid': 'test-dashboard'}))
    app.sess_mgr = SimpleNamespace(session_list=[])
    app.platform_mgr = PlatformManager(app)
    relative = 'pkg/platform/adapters/websocket/manifest.yaml'
    manifest = yaml.safe_load((Path(__file__).parents[3] / 'src/langbot' / relative).read_text())
    app.platform_mgr.adapter_components = [Component('builtin', manifest, relative)]
    await WebSocketChatRouterGroup(app, client.app).initialize()
    response = await client.post(
        '/api/v1/files/documents',
        headers=case.headers,
        files={'file': FileStorage(io.BytesIO(BODY), filename='document.bin')},
    )
    uploaded = (await response.get_json())['data']
    auth = dict(
        type='authenticate',
        workspace_uuid=case.context.workspace_uuid,
        token=case.headers['Authorization'].removeprefix('Bearer '),
    )
    incoming = asyncio.Queue()

    async def listener(event, adapter):
        await incoming.put((event, adapter))

    @asynccontextmanager
    async def connect(kind, dialog=''):
        async with client.websocket(f'{PATH}/connect?session_type={kind}{dialog}') as socket:
            await socket.send_json(auth)
            assert (await socket.receive_json())['type'] == 'connected'
            proxy = app.platform_mgr.websocket_proxy_bots[case.context.workspace_uuid]
            assert type(proxy.adapter).__module__.endswith('adapters.websocket.adapter')
            proxy.adapter.listeners[events.FriendMessage if kind == 'person' else events.GroupMessage] = listener
            yield socket
            await socket.send_json({'type': 'disconnect'})

    document = dict(
        type='message', stream=False, message=[dict(type='File', path=uploaded['file_id'], name='document.bin')]
    )
    return SimpleNamespace(app=app, case=case, connect=connect, incoming=incoming, uploaded=uploaded, document=document)


@pytest.mark.parametrize('kind', ['person', 'group'])
async def test_http_upload_reaches_registered_adapter_and_runner(input_actions, kind, dashboard):
    x = input_actions
    case = x.case
    app, uploaded, incoming = dashboard.app, dashboard.uploaded, dashboard.incoming
    asset = uploaded['artifact_id']
    async with asyncio.timeout(15), dashboard.connect(kind) as socket:
        await socket.send_json(dashboard.document)
        first = await socket.receive_json()
        assert first['type'] == 'user_message'
        event, turn = await incoming.get()
        assert not turn.stream_enabled
        x.query.message_chain = event.message_chain
        run = await _start_run(case, x.run_id)
        assert await run_context(x.query).inputs.bind(app, x.query, run)
        try:
            assert [p['holder_type'] for p in await _pins(case, asset)] == ['run_input']
            result = await x.raw(x.arguments)
            assert result.code == 0 and base64.b64decode(result.data['content']) == BODY
            assert await _count(case) == 1
        finally:
            run_context(x.query).inputs.close()
            await app.artifact_service.release_run_inputs(run)
            await _end_run(case, run)
        await socket.send_json(dict(type='message', stream=True, message=[dict(type='Plain', text='next')]))
        assert (await socket.receive_json())['type'] == 'user_message'
        second, next_turn = await incoming.get()
        assert second.message_chain.source.id != event.message_chain.source.id
        assert next_turn.stream_enabled and not turn.stream_enabled
        await socket.send_json({'type': 'ping'})
        assert (await socket.receive_json())['type'] == 'pong'
    response = await case.a.client.get(f'{PATH}/messages/{kind}', headers=case.headers)
    history = (await response.get_json())['data']['messages']
    assert len(history) == 2
    for marker in (asset, uploaded['file_id'], base64.b64encode(BODY).decode(), '_dashboard_upload'):
        assert marker not in json.dumps([history, first])
    assert not await _pins(case, asset)
    await _expire(case.a, case.context, asset)
    assert await case.b.app.artifact_service.collect_expired(_system(case)) == 1


@pytest.mark.parametrize('reset', [False, True], ids=['parallel', 'reset'])
async def test_history_numbers_follow_document_acceptance(dashboard, monkeypatch, reset):
    case = dashboard.case
    paused, resume = asyncio.Event(), asyncio.Event()
    handoff = dashboard.app.artifact_service.handoff_document_uploads

    async def delayed_handoff(*args, **kwargs):
        paused.set()
        await resume.wait()
        return await handoff(*args, **kwargs)

    monkeypatch.setattr(dashboard.app.artifact_service, 'handoff_document_uploads', delayed_handoff)
    dialog = f'session_id={uuid.uuid4()}'
    async with (
        asyncio.timeout(15),
        dashboard.connect('person', f'&{dialog}') as sender,
        dashboard.connect('person', f'&{dialog}') as peer,
    ):
        await sender.send_json(dashboard.document)
        try:
            await paused.wait()
            if reset:
                response = await case.a.client.post(f'{PATH}/reset/person?{dialog}', headers=case.headers)
                assert (await response.get_json())['code'] == 0
            await peer.send_json(dict(type='message', message=[dict(type='Plain', text='during upload')]))
            first, _ = await dashboard.incoming.get()
            assert isinstance(first.message_chain[1], message.Plain)
        finally:
            resume.set()
        second, _ = await dashboard.incoming.get()
        assert isinstance(second.message_chain[1], message.File)
        for socket in (sender, peer):
            frames = [await socket.receive_json(), await socket.receive_json()]
            assert all(frame['type'] == 'user_message' for frame in frames)
            assert [frame['data']['id'] for frame in frames] == [1, 2]

    response = await case.a.client.get(f'{PATH}/messages/person?{dialog}', headers=case.headers)
    history = (await response.get_json())['data']['messages']
    assert [item['id'] for item in history] == [1, 2]


@pytest.mark.parametrize('kind', ['person', 'group'])
async def test_explicit_reply_reaches_originating_debug_socket_and_history(dashboard, kind):
    case = dashboard.case
    dialog = f'session_id={uuid.uuid4()}'
    async with asyncio.timeout(10), dashboard.connect(kind, f'&{dialog}') as socket:
        await socket.send_json(dict(type='message', message=[dict(type='Plain', text='question')]))
        inbound = await socket.receive_json()
        event, adapter = await dashboard.incoming.get()
        target = event.group.id if kind == 'group' else event.sender.id
        answer = message.MessageChain([message.Plain(text='answer')])
        published = await adapter.send_message(kind, target, answer)
        # A new history bucket starts at 1 even if the tool claims success.
        assert published['id'] == inbound['data']['id'] + 1
        assert (await socket.receive_json()) == {'type': 'response', 'session_type': kind, 'data': published}
    history = await case.a.client.get(f'{PATH}/messages/{kind}?{dialog}', headers=case.headers)
    items = (await history.get_json())['data']['messages']
    assert [(item['id'], item['role'], item['content']) for item in items] == [
        (1, 'user', 'question'),
        (2, 'assistant', 'answer'),
    ]
