"""Exercise the dashboard router and the adapter selected by the built-in manifest."""

# ruff: noqa: F811
import asyncio
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from quart.datastructures import FileStorage
import yaml
from langbot_plugin.api.entities.builtin.platform import events

from langbot.pkg.agent.runner import input_spool
from langbot.pkg.agent.runner.dashboard_inputs import bind_run_inputs
from langbot.pkg.api.http.controller.groups.pipelines.websocket_chat import WebSocketChatRouterGroup
from langbot.pkg.core.app import Application
from langbot.pkg.discover.engine import Component
from langbot.pkg.platform.botmgr import PlatformManager
from tests.integration.storage.test_artifact_management import _pins, _system
from tests.integration.storage.test_artifact_run_outputs import _start_run, _end_run
from tests.integration.storage.test_artifacts import (
    _expire,
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.integration.storage.test_input_artifact_actions import input_actions, _count  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
PATH = '/api/v1/pipelines/test-dashboard/ws'
BODY = b'websocket document\x00\xff'


@pytest.mark.parametrize('kind', ['person', 'group'])
async def test_http_upload_reaches_registered_adapter_and_runner(input_actions, kind):
    x = input_actions
    case = x.case
    client, app = case.a.client, Application()
    vars(app).update(vars(case.a.app))
    app.pipeline_service = SimpleNamespace(get_pipeline=AsyncMock(return_value={'uuid': 'test-dashboard'}))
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
    asset = uploaded['artifact_id']
    auth = dict(
        type='authenticate',
        workspace_uuid=case.context.workspace_uuid,
        token=case.headers['Authorization'].removeprefix('Bearer '),
    )
    incoming = asyncio.Queue()

    async def listener(event, adapter):
        await incoming.put((event, adapter))

    async with asyncio.timeout(15), client.websocket(f'{PATH}/connect?session_type={kind}') as socket:
        await socket.send_json(auth)
        assert (await socket.receive_json())['type'] == 'connected'
        proxy = app.platform_mgr.websocket_proxy_bots[case.context.workspace_uuid]
        assert type(proxy.adapter).__module__.endswith('adapters.websocket.adapter')
        proxy.adapter.listeners[events.FriendMessage if kind == 'person' else events.GroupMessage] = listener
        await socket.send_json(
            dict(
                type='message', stream=False, message=[dict(type='File', path=uploaded['file_id'], name='document.bin')]
            )
        )
        first = await socket.receive_json()
        assert first['type'] == 'user_message'
        event, turn = await incoming.get()
        assert not turn.stream_enabled
        x.query.message_chain = event.message_chain
        run = await _start_run(case, x.run_id)
        assert await bind_run_inputs(app, x.query, run)
        try:
            assert [p['holder_type'] for p in await _pins(case, asset)] == ['run_input']
            result = await x.raw(x.arguments)
            assert result.code == 0 and base64.b64decode(result.data['content']) == BODY
            assert await _count(case) == 1
        finally:
            input_spool.release(x.query)
            await app.artifact_service.release_run_inputs(run)
            await _end_run(case, run)
        await socket.send_json(dict(type='message', stream=True, message=[dict(type='Plain', text='next')]))
        assert (await socket.receive_json())['type'] == 'user_message'
        second, next_turn = await incoming.get()
        assert second.message_chain.source.id != event.message_chain.source.id
        assert next_turn.stream_enabled and not turn.stream_enabled
        await socket.send_json({'type': 'ping'})
        assert (await socket.receive_json())['type'] == 'pong'
        await socket.send_json({'type': 'disconnect'})
    response = await client.get(f'{PATH}/messages/{kind}', headers=case.headers)
    history = (await response.get_json())['data']['messages']
    assert len(history) == 2
    for marker in (asset, uploaded['file_id'], base64.b64encode(BODY).decode(), '_dashboard_upload'):
        assert marker not in json.dumps([history, first])
    assert not await _pins(case, asset)
    await _expire(case.a, case.context, asset)
    assert await case.b.app.artifact_service.collect_expired(_system(case)) == 1
