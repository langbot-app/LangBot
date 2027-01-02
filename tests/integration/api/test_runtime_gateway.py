"""Real WebSocket admission, HTTP callbacks and revocation against disposable Core storage."""

import asyncio
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from quart.testing.connections import WebsocketDisconnectError
import sqlalchemy as sa

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, File
from langbot.pkg.agent.runner.event_log_store import EventLogStore
from langbot.pkg.agent.runner.run_context import RunContext
from langbot.pkg.agent.runner.errors import RunnerExecutionError
from langbot.pkg.agent.runner.runtime_gateway import gateway_for
from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.controller.groups.runtimes import RuntimesRouterGroup
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.utils.execution_lease import host_execution_lease
from tests.integration.api.test_workspaces import (
    _auth,
    new_workspace_api,  # noqa: F401
    workspace_api,  # noqa: F401
)


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
_WS = '/api/v1/runtimes/ws'
_HELLO = {'type': 'runtime.hello', 'version': 1, 'runtime_id': 'desk', 'harnesses': ['opencode']}
_RUNNER = 'runtime:desk/opencode'


@pytest.fixture
async def runtime(workspace_api):  # noqa: F811
    ap, client, engine, owner = workspace_api
    await RuntimesRouterGroup(ap, client.app).initialize()
    binding = await ap.workspace_service.get_execution_binding()
    context = ExecutionContext(binding.instance_uuid, binding.workspace_uuid, binding.placement_generation)
    key = await client.post(
        '/api/v1/apikeys', headers=_auth(owner), json={'name': 'edge', 'scopes': ['runtime.operate']}
    )
    credential = (await key.get_json())['data']['key']
    run_id = str(uuid4())
    registry = get_session_registry()
    query = SimpleNamespace(
        _execution_context=context, message_chain=MessageChain([File(name='a.txt', base64='YWJjZA==')])
    )
    state = RunContext.start(query, run_id, context)
    await registry.register(
        run_id,
        _RUNNER,
        None,
        'runtime/desk',
        {},
        workspace_id=context.workspace_uuid,
        execution_query=query,
        conversation_id='room',
        available_apis={'input_attachments': True, 'steering_pull': True, 'steering_ack': True},
    )
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(AgentRun).values(
                workspace_id=context.workspace_uuid,
                run_id=run_id,
                runner_id=_RUNNER,
                status='running',
                **host_execution_lease(),
            )
        )
    try:
        yield SimpleNamespace(
            ap=ap,
            client=client,
            engine=engine,
            owner=owner,
            credential=credential,
            headers=_auth(credential['key']),
            ctx=context,
            run_id=run_id,
            api=gateway_for(ap),
            url=f'/api/v1/runtimes/runs/{run_id}/input.read',
            state=state,
            start={'run_id': run_id, 'harness': {'id': 'opencode'}, 'prompt': 'hello'},
        )
    finally:
        state.release()
        await registry.unregister(run_id)


@asynccontextmanager
async def _connect(r, **features):
    async with r.client.websocket(_WS, headers=r.headers) as socket:
        await socket.send_json(_HELLO | features)
        assert await socket.receive_json() == {'type': 'runtime.ready', 'version': 1}
        yield socket


@asynccontextmanager
async def _started(r, socket, *, timeout=5):
    async with aclosing(r.api.run(r.ctx, 'desk', r.start, timeout=timeout)) as stream:
        first = asyncio.create_task(anext(stream))
        try:
            message = await asyncio.wait_for(socket.receive_json(), timeout=3)
            assert message['type'] == 'run.start' and message['run_id'] == r.run_id
            assert message['expires_at'] <= time.time() + timeout + 1
            assert r.credential['key'] not in str(message)
            yield first, stream, _auth(message['run_token'])
        finally:
            if not first.done():
                first.cancel()
            await asyncio.gather(first, return_exceptions=True)


async def _rejected(r, headers, hello):
    async with r.client.websocket(_WS, headers=headers) as socket:
        await socket.send_json(hello)
        with pytest.raises(WebsocketDisconnectError):
            await socket.receive_json()


async def test_runtime_key_and_workspace_registration(runtime):
    r = runtime
    readonly = await r.client.post(
        '/api/v1/apikeys', headers=_auth(r.owner), json={'name': 'read', 'scopes': ['resource.view']}
    )
    await _rejected(r, _auth((await readonly.get_json())['data']['key']['key']), _HELLO)
    await _rejected(r, {'Cookie': f'Authorization={r.owner}'}, _HELLO)
    await _rejected(r, {**r.headers, 'X-Workspace-Id': 'other'}, _HELLO)
    for extra in ({'runtime_id': 'x' * 64}, {'version': True}, {'harnesses': ['a/b']}, {'harnesses': ['a', 'a']}):
        await _rejected(r, r.headers, {**_HELLO, **extra})
    async with _connect(r) as socket:
        await _rejected(r, r.headers, _HELLO)
        assert r.api.available(r.ctx) == [('desk', 'opencode')]
        for other in (replace(r.ctx, workspace_uuid='other'), replace(r.ctx, placement_generation=50)):
            assert r.api.available(other) == []
            with pytest.raises(RunnerExecutionError):
                await anext(r.api.run(other, 'desk', r.start, timeout=1))
        await socket.send_json({'type': 'runtime.ping'})
        assert (await socket.receive_json())['type'] == 'runtime.pong'
    assert not r.api.available(r.ctx)


async def test_control_stream_and_run_scoped_http(runtime):
    r = runtime
    async with _connect(r) as socket, _started(r, socket) as (first, stream, headers):
        assert await r.api.steer(r.run_id, 'adjust')
        assert await socket.receive_json() == {'type': 'run.steer', 'run_id': r.run_id, 'text': 'adjust'}
        for invalid in (r.headers, {}, {**headers, 'X-Workspace-Id': 'other'}):
            assert (await r.client.post(r.url, headers=invalid)).status_code == 403
        assert (await r.client.post(r.url.replace(r.run_id, 'other'), headers=headers)).status_code == 403
        assert r.state.inputs.spool is None and r.state.box is None
        res = await r.client.post(r.url, headers=headers, json={'ref': 'att-1', 'offset': 1, 'length': 2})
        assert res.status_code == 200 and await res.get_data() == b'bc' and res.headers['X-File-Size'] == '4'
        for typ, content in (('message.delta', 'ye'), ('message.delta', 's'), ('message.completed', 'yes')):
            await socket.send_json(
                {'type': 'run.event', 'run_id': r.run_id, 'event': {'type': typ, 'data': {'content': content}}}
            )
        await socket.send_json({'type': 'run.completed', 'run_id': r.run_id})
        assert (await first)['data']['chunk']['all_content'] == 'ye'
        assert (await anext(stream))['data']['chunk'] == {'role': 'assistant', 'content': 's', 'all_content': 'yes'}
        assert (await anext(stream))['data']['message'] == {'role': 'assistant', 'content': 'yes'}
        end = await anext(stream)
        assert end['type'] == 'run.completed' and 'message' not in end['data']
        assert (await r.client.post(r.url, headers=headers)).status_code == 403
        assert r.state.inputs.spool is not None and r.state.box is None


@pytest.mark.parametrize('reason', ['revoked', 'unregistered', 'cancelled', 'other-host'])
async def test_callback_rechecks_original_grant(runtime, reason):
    r = runtime
    async with _connect(r) as socket, _started(r, socket) as (_, stream, headers):
        assert (await r.client.post(r.url, headers=headers, json={'ref': 'att-1'})).status_code == 200
        if reason == 'revoked':
            reply = await r.client.delete(f'/api/v1/apikeys/{r.credential["id"]}', headers=_auth(r.owner))
            assert reply.status_code == 200
        elif reason == 'unregistered':
            registry = get_session_registry()
            await registry.unregister(r.run_id)
            await registry.register(r.run_id, _RUNNER, None, 'runtime/desk', {}, workspace_id=r.ctx.workspace_uuid)
        else:
            fields = (
                {'cancel_requested_at': sa.func.now()} if reason == 'cancelled' else {'execution_owner_id': 'other'}
            )
            async with r.engine.begin() as conn:
                await conn.execute(sa.update(AgentRun).where(AgentRun.run_id == r.run_id).values(**fields))
        assert (await r.client.post(r.url, headers=headers)).status_code == 403
        assert r.state.inputs.spool is not None and r.state.box is None


async def test_cancel_and_timeout_fence_late_results(runtime):
    r = runtime
    async with _connect(r) as socket:
        async with _started(r, socket) as (first, stream, headers):
            assert await r.api.cancel(r.run_id)
            assert (await socket.receive_json())['type'] == 'run.cancel'
            assert (await first)['type'] == 'run.cancelled'
            assert not await r.api.cancel(r.run_id)
            assert (await r.client.post(r.url, headers=headers)).status_code == 403
        async with _started(r, socket, timeout=0.1) as (first, stream, headers):
            with pytest.raises(TimeoutError):
                await first
            assert (await socket.receive_json())['type'] == 'run.cancel'
            assert (await r.client.post(r.url, headers=headers)).status_code == 403


async def test_disconnect_releases_registry_and_rejects_stale_grants(runtime):
    r = runtime
    async with _connect(r) as socket, _started(r, socket) as (first, stream, headers):
        await socket.disconnect()
        assert (await first)['type'] == 'run.failed'
        assert (await r.client.post(r.url, headers=headers)).status_code == 403
    async with _connect(r) as replacement:
        assert (await r.client.post(r.url, headers=headers)).status_code == 403
        await replacement.send_json({'type': 'runtime.ping'})
        assert (await replacement.receive_json())['type'] == 'runtime.pong'


async def test_steering_not_visible_before_commit_and_acknowledged_once(runtime):
    r = runtime
    registry = get_session_registry()
    store = EventLogStore(r.engine)
    async with _connect(r) as socket, _started(r, socket):
        source = str(uuid4())
        await registry.enqueue_steering(
            r.run_id,
            {
                'event': {'event_id': source},
                'input': {'text': 'continue'},
                '_steering_pending': True,
                'conversation': {'workspace_id': r.ctx.workspace_uuid, 'conversation_id': 'room'},
            },
        )
        r.api.wake_steering(r.run_id)
        await socket.send_json({'type': 'runtime.ping'})
        assert (await socket.receive_json())['type'] == 'runtime.pong'
        await store.append_event(
            event_id=source,
            event_type='message.received',
            source='platform',
            run_id=r.run_id,
            runner_id=_RUNNER,
            workspace_id=r.ctx.workspace_uuid,
            conversation_id='room',
            metadata={'steering': {'status': 'queued', 'scope': 'conversation'}},
        )
        assert await registry.complete_steering_enqueue(r.run_id, source, persisted=True)
        r.api.wake_steering(r.run_id)
        frame = await asyncio.wait_for(socket.receive_json(), 3)
        assert frame['type'] == 'run.steer' and frame['text'] == 'continue'
        assert (await store.get_event(source))['metadata']['steering']['status'] == 'claimed'
        ack = {'type': 'run.steer.ack', 'run_id': r.run_id, 'delivery_id': frame['delivery_id']}
        await socket.send_json({**ack, 'delivery_id': 'unknown'})
        r.api.wake_steering(r.run_id)
        await socket.send_json({'type': 'runtime.ping'})
        assert (await socket.receive_json())['type'] == 'runtime.pong'
        assert len((await registry.get(r.run_id))['steering_queue']) == 1
        await socket.send_json(ack)
        await socket.send_json(ack)
        await socket.send_json({'type': 'runtime.ping'})
        assert (await socket.receive_json())['type'] == 'runtime.pong'
        assert not (await registry.get(r.run_id))['steering_queue']
        assert (await store.get_event(source))['metadata']['steering']['status'] == 'acknowledged'


async def test_live_control_and_binary_callbacks_share_one_listener(runtime):
    import socket

    import aiohttp
    from hypercorn.asyncio import serve
    from hypercorn.config import Config

    r = runtime
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    port = listener.getsockname()[1]
    config = Config()
    config.bind = [f'fd://{listener.detach()}']
    stop = asyncio.Event()
    server = asyncio.create_task(serve(r.client.app, config, shutdown_trigger=stop.wait))
    try:
        async with asyncio.timeout(10), aiohttp.ClientSession() as client:
            async with client.ws_connect(f'ws://127.0.0.1:{port}{_WS}', headers=r.headers) as ws:
                await ws.send_json(_HELLO)
                assert (await ws.receive_json())['type'] == 'runtime.ready'
                async with _started(r, ws) as (first, stream, headers):
                    async with client.post(
                        f'http://127.0.0.1:{port}{r.url}', headers=headers, json={'ref': 'att-1'}
                    ) as res:
                        assert res.status == 200 and await res.read() == b'abcd'
                    await ws.send_json({'type': 'run.completed', 'run_id': r.run_id})
                    assert (await first)['type'] == 'run.completed'
    finally:
        stop.set()
        await server


async def test_metadata_works_while_plugin_runtime_offline(runtime):
    from langbot.pkg.agent.runner.registry import RunnerRegistry
    from langbot.pkg.api.http.service.agent import AgentService
    from langbot.pkg.api.http.service.pipeline import PipelineService
    from langbot.pkg.plugin.connector import PluginRuntimeConnector
    from langbot.pkg.workspace.errors import WorkspaceGenerationMismatchError

    r = runtime
    ap = r.ap
    connector = object.__new__(PluginRuntimeConnector)
    connector.ap = ap
    connector.is_enable_plugin = True
    connector.require_workspace_context = AsyncMock(side_effect=AssertionError('Plugin transport cannot be required'))
    ap.plugin_connector = connector
    ap.runner_registry = RunnerRegistry(ap)
    ap.pipeline_config_meta_ai = {'name': 'ai', 'stages': [{'name': 'runner', 'config': [{'name': 'id'}]}]}
    ap.pipeline_config_meta_speech = {}
    ap.pipeline_config_meta_output = {}
    ap.pipeline_service = PipelineService(ap)
    ap.mcp_service = SimpleNamespace(get_mcp_servers=AsyncMock(return_value=[]))
    ap.skill_service = SimpleNamespace(list_skills=AsyncMock(return_value=[]))
    ap.pipeline_service.get_pipeline = AsyncMock(return_value={'config': {'ai': {'runner': {'id': _RUNNER}}}})
    async with _connect(r), ap.persistence_mgr.tenant_scope(r.ctx.workspace_uuid):
        data = await AgentService(ap).get_agent_metadata(r.ctx)
        options = data['runner_config']['stages'][0]['config'][0]['options']
        assert [row['name'] for row in options] == [_RUNNER]
        assert data['event_processors'] == []
        assert (await ap.runner_registry.get(r.ctx, _RUNNER)).source == 'runtime'
        assert not (await ap.pipeline_service.get_pipeline_extensions(r.ctx, 'pipeline'))['available_plugins']
        with pytest.raises(WorkspaceGenerationMismatchError):
            await ap.runner_registry.list_runners(replace(r.ctx, placement_generation=42))
        connector.require_workspace_context.assert_not_awaited()


async def test_revocation_during_http_body_stops_dispatch(runtime):
    r = runtime
    async with _connect(r) as socket, _started(r, socket) as (_, stream, headers):
        async with r.client.request(r.url, method='POST', headers=headers) as request:
            await request.send(b'{"ref":')
            async with asyncio.timeout(3):
                while not r.api._runs[r.run_id].callbacks:
                    await asyncio.sleep(0.005)
            result = await r.client.delete(f'/api/v1/apikeys/{r.credential["id"]}', headers=_auth(r.owner))
            assert result.status_code == 200
            await request.send(b'"att-1"}')
            await request.send_complete()
        assert (await request.as_response()).status_code == 403
        assert r.state.inputs.spool is None and r.state.box is None


async def test_invalid_event_fails_one_run_without_dispatching_host_actions(runtime):
    r = runtime
    async with _connect(r) as socket, _started(r, socket) as (first, stream, headers):
        await socket.send_json(
            {
                'type': 'run.event',
                'run_id': r.run_id,
                'event': {'type': 'action.requested', 'data': {'action': 'event_reply'}},
            }
        )
        assert (await first)['type'] == 'run.failed'
        assert (await socket.receive_json())['type'] == 'run.cancel'
        assert (await r.client.post(r.url, headers=headers)).status_code == 403
        assert r.api.available(r.ctx) == [('desk', 'opencode')]


async def test_a_slow_steering_turn_does_not_block_or_repeat_another(runtime):
    r = runtime
    registry = get_session_registry()
    store = EventLogStore(r.engine)
    async with _connect(r) as socket, _started(r, socket):
        frames = []
        for text in ['', 'first', 'second']:
            source = str(uuid4())
            await store.append_event(
                source,
                'message.received',
                'platform',
                workspace_id=r.ctx.workspace_uuid,
                conversation_id='room',
                run_id=r.run_id,
                runner_id=_RUNNER,
                metadata={'steering': {'status': 'queued', 'scope': 'conversation'}},
            )
            await registry.enqueue_steering(r.run_id, {'event': {'event_id': source}, 'input': {'text': text}})
            if not text:
                empty_source = source
                continue
            r.api.wake_steering(r.run_id)
            frame = await asyncio.wait_for(socket.receive_json(), 3)
            assert (await store.get_event(empty_source))['metadata']['steering']['status'] == 'acknowledged'
            assert frame['type'] == 'run.steer' and frame['text'] == text
            frames.append(frame)
            # A long ACP turn may outlive the registry's fallback recovery lease.
            (await registry.get(r.run_id))['steering_queue'][0]['_steering_lease_expires_at'] = 1
        for frame in frames:
            await socket.send_json({'type': 'run.steer.ack', 'run_id': r.run_id, 'delivery_id': frame['delivery_id']})
        await socket.send_json({'type': 'runtime.ping'})
        assert (await socket.receive_json())['type'] == 'runtime.pong'
        assert not (await registry.get(r.run_id))['steering_queue']


async def test_runtime_http_rejects_invalid_body_before_dispatch(runtime):
    r = runtime
    async with _connect(r) as socket, _started(r, socket) as (_, stream, headers):
        for body in (b'[]', b'{'):
            assert (await r.client.post(r.url, headers=headers, data=body)).status_code == 400
        upload = r.url.replace('/input.read', '/output.upload')
        assert (await r.client.post(upload, headers=headers, json={})).status_code == 400
        response = await r.client.post(r.url, headers=headers, data=b' ' * (256 * 1024 + 1))
        assert response.status_code == 413
        assert r.state.inputs.spool is None and r.state.box is None
        assert (await r.client.post(r.url, headers=headers, json={'ref': 'att-1'})).status_code == 200


_MACHINES = '/api/v1/runtimes'


async def _options(r, node='desk', member=None, **query):
    return await r.client.post(
        f'{_MACHINES}/{node}/options', headers=_auth(member or r.owner), json={'harness': 'opencode', **query}
    )


async def _reply_options(socket, probe, options, **extra):
    await socket.send_json(
        {'type': 'runtime.options.result', 'request_id': probe['request_id'], 'options': options, **extra}
    )


async def test_runtime_options_isolated_by_connection_and_filtered(runtime):
    from langbot.pkg.agent.runner.runtime_catalog import connected_runners

    r = runtime
    async with _connect(r, runtime_options=True) as a, _connect(r, runtime_options=True, runtime_id='other') as b:
        runners = await connected_runners(r.ap, r.ctx, r.ctx)
        assert len(runners) == 2
        for runner in runners:
            field = next(f for f in runner.config_schema if f['name'] == 'runtime-options')
            assert field['runtime_id'] == runner.plugin_name and field['harness_id'] == 'opencode'
            assert field['default'] == {}
        assert not await connected_runners(r.ap, replace(r.ctx, placement_generation=42), r.ctx)
        assert (await _options(r, member=r.credential['key'])).status_code == 401
        assert (await _options(r, harness='codex')).status_code == 404
        assert (await _options(r, command='something')).status_code == 400
        assert (await _options(r, harness=None)).status_code == 400
        assert (await _options(r, provider='a', model='b/test')).status_code == 400
        first = asyncio.create_task(_options(r, provider='a', model='a/test'))
        second = asyncio.create_task(_options(r, 'other', provider='b'))
        x, y = await asyncio.wait_for(asyncio.gather(a.receive_json(), b.receive_json()), 3)
        assert x['type'] == y['type'] == 'runtime.options'
        assert len(x['request_id']) == 32 and x['request_id'] != y['request_id']
        assert x['harness'] == {'id': 'opencode', 'protocol': 'acp-v1', 'command': 'opencode', 'args': ['acp']}
        assert x['provider'] == 'a' and x['model'] == 'a/test'
        assert y['provider'] == 'b' and not y.get('model')
        # A different connection cannot answer even with the exact correlation ID.
        await _reply_options(b, x, {'providers': ['wrong']})
        await _reply_options(
            b,
            y,
            {'providers': ['backup'], 'models': None, 'current_model': 'b/old', 'current_effort': 'low'},
            error='unavailable',
        )
        assert (await (await second).get_json())['data'] == {'providers': ['backup'], 'models': [], 'efforts': []}
        await _reply_options(
            a,
            x,
            {
                'providers': ['a'],
                'models': [{'id': 'a/test', 'provider': 'a', 'efforts': ['high'], 'url': 'private'}],
                'efforts': None,
                'credentials': 'private',
                'current_model': 'a/test',
                'current_effort': 'high',
                'current_provider': 'private',
            },
        )
        response = await first
        assert response.headers['Cache-Control'] == 'no-store'
        assert (await response.get_json())['data'] == {
            'providers': ['a'],
            'models': [{'id': 'a/test', 'provider': 'a', 'efforts': ['high']}],
            'efforts': [],
            'current_model': 'a/test',
            'current_effort': 'high',
        }


async def test_current_runtime_values_are_scoped_to_the_exact_probe(runtime):
    r = runtime
    async with _connect(r, runtime_options=True) as socket:

        async def query(**filters):
            task = asyncio.create_task(_options(r, **filters))
            probe = await asyncio.wait_for(socket.receive_json(), 3)
            return task, probe

        first, x = await query(model='work/first')
        second, y = await query(model='work/second')
        # A late reply cannot change the second probe, even on the same machine.
        await _reply_options(socket, y, {'current_model': 'work/second', 'current_effort': 'medium'})
        await _reply_options(socket, x, {'current_model': 'work/second', 'current_effort': 'low'})
        empty = {'providers': [], 'models': [], 'efforts': []}
        assert (await (await first).get_json())['data'] == empty
        assert (await (await second).get_json())['data'] == {
            **empty,
            'current_model': 'work/second',
            'current_effort': 'medium',
        }
        third, z = await query()
        await _reply_options(socket, z, {'models': [{'id': 'work/only'}], 'efforts': ['low']})
        assert (await (await third).get_json())['data'] == {
            **empty,
            'models': [{'id': 'work/only'}],
            'efforts': ['low'],
        }


async def test_runtime_option_lifecycle_and_limits(runtime, monkeypatch):
    from langbot.pkg.agent.runner import runtime_gateway

    r = runtime
    async with _connect(r, runtime_options=True) as socket:
        pending = [asyncio.create_task(_options(r)) for _ in range(2)]
        probes = [await asyncio.wait_for(socket.receive_json(), 3) for _ in pending]
        assert (await _options(r)).status_code == 429
        await _reply_options(socket, probes[0], {'models': [{'id': 'https://private-host'}]})
        await _reply_options(socket, probes[1], {}, error='unavailable')
        assert [response.status_code for response in await asyncio.gather(*pending)] == [503, 503]
        with monkeypatch.context() as patch:
            patch.setattr(runtime_gateway, '_OPTIONS_TIMEOUT', 1)
            assert (await _options(r)).status_code == 504
        late = await asyncio.wait_for(socket.receive_json(), 3)
        await _reply_options(socket, late, {'providers': ['stale']})
        waiting = asyncio.create_task(_options(r))
        assert (await asyncio.wait_for(socket.receive_json(), 3))['request_id'] != late['request_id']
    assert (await asyncio.wait_for(waiting, 3)).status_code == 503
    assert (await _options(r)).status_code == 404


async def test_runtime_options_never_fall_back_on_old_client(runtime):
    from langbot.pkg.agent.runner.runtime_catalog import connected_runners

    r = runtime
    await _rejected(r, r.headers, _HELLO | {'runtime_options': 'yes'})
    async with _connect(r) as socket:
        (runner,) = await connected_runners(r.ap, r.ctx, r.ctx)
        assert not any(item['name'] == 'runtime-options' for item in runner.config_schema)
        assert (await _options(r)).status_code == 503
        selection = {'model': 'corp/reviewer', 'provider': 'corp', 'effort': 'medium'}
        start = r.start | {'runtime_options': selection}
        with pytest.raises(RunnerExecutionError, match='does not support'):
            await anext(r.api.run(r.ctx, 'desk', start, timeout=2))
        await socket.send_json({'type': 'runtime.ping'})
        assert await socket.receive_json() == {'type': 'runtime.pong'}
    async with _connect(r, runtime_options=True) as socket:
        async with aclosing(r.api.run(r.ctx, 'desk', start, timeout=3)) as stream:
            first = asyncio.create_task(anext(stream))
            frame = await asyncio.wait_for(socket.receive_json(), 3)
            assert frame['type'] == 'run.start' and frame['runtime_options'] == selection
            await socket.send_json({'type': 'run.completed', 'run_id': r.run_id})
            assert (await first)['type'] == 'run.completed'


async def _invite(r, *, shared=False):
    res = await r.client.post(
        _MACHINES + '/pair', headers=_auth(r.owner), json={'name': 'Developer laptop', 'shared': shared}
    )
    assert res.status_code == 200, await res.get_json()
    assert res.headers['Cache-Control'] == 'no-store'
    payload = (await res.get_json())['data']
    assert payload['expires_in'] == 300 and payload['runtime_id'].startswith('rt-')
    return payload


async def _exchange(r, invite):
    return await r.client.post(_MACHINES + '/pair/exchange', headers=_auth(invite['code']), json={})


async def _devices(r, token=None):
    res = await r.client.get(_MACHINES, headers=_auth(token or r.owner))
    assert res.status_code == 200, await res.get_json()
    assert res.headers['Cache-Control'] == 'no-store'
    data = (await res.get_json())['data']
    assert 'lbp_' not in str(data) and 'lbd_' not in str(data)
    return {item['runtime_id']: item for item in data['items']}


async def test_pair_once_empty_inventory_then_reconnect_and_revoke(runtime):
    r = runtime
    invite = await _invite(r)
    node = invite['runtime_id']
    assert (await _devices(r))[node]['status'] == 'pending'
    assert await r.ap.apikey_service.authenticate_api_key(invite['code']) is None
    responses = await asyncio.gather(_exchange(r, invite), _exchange(r, invite))
    assert sorted(response.status_code for response in responses) == [200, 403]
    response = next(res for res in responses if res.status_code == 200)
    key = (await response.get_json())['data']['credential']
    assert await r.ap.apikey_service.authenticate_api_key(key) is None
    assert (await r.client.delete(_MACHINES + '/pair/' + node, headers=_auth(r.owner))).status_code == 200
    keys = (await (await r.client.get('/api/v1/apikeys', headers=_auth(r.owner))).get_json())['data']
    assert keys and node not in str(keys)
    await _rejected(r, _auth(key), _HELLO)
    hello = {
        **_HELLO,
        'runtime_id': node,
        'harnesses': [],
        'detected': ['opencode'],
        'missing_adapters': ['codex'],
        'lbctl_version': '1.2.3',
    }
    await _rejected(r, r.headers, hello | {'harnesses': ['opencode']})
    async with r.client.websocket(_WS, headers=_auth(key)) as socket:
        await socket.send_json(hello)
        assert (await socket.receive_json())['type'] == 'runtime.ready'
        item = (await _devices(r))[node]
        assert item['online'] and item['mine'] and not item['shared'] and item['manageable']
        assert item['detected'] == ['opencode'] and item['missing_adapters'] == ['codex']
        assert not r.api.available(r.ctx)
    item = (await _devices(r))[node]
    assert item['status'] == 'offline' and item['lbctl_version'] == '1.2.3' and item['last_seen']
    path = _MACHINES + '/' + node
    assert (
        await r.client.patch(path, headers=_auth(r.owner), json={'name': 'Team server', 'shared': True})
    ).status_code == 200
    async with r.client.websocket(_WS, headers=_auth(key)) as socket:
        await socket.send_json(hello | {'harnesses': ['opencode']})
        assert (await socket.receive_json())['type'] == 'runtime.ready'
        assert r.api.available(r.ctx) == [(node, 'opencode')]
        item = (await _devices(r))[node]
        assert item['name'] == 'Team server' and item['shared']
        assert (await r.client.delete(path, headers=_auth(r.owner))).status_code == 200
        assert (await asyncio.wait_for(socket.receive_json(), 3))['type'] == 'runtime.revoked'
        assert not r.api.available(r.ctx)
    await _rejected(r, _auth(key), hello)
    await _rejected(r, r.headers, hello | {'harnesses': ['opencode']})
    assert node not in await _devices(r)
    assert (await _invite(r))['runtime_id'] != node


async def test_paired_antigravity_requires_approval_before_model_discovery(runtime):
    from langbot.pkg.agent.runner.runtime_catalog import connected_runners

    r = runtime
    invite = await _invite(r)
    node = invite['runtime_id']
    key = (await (await _exchange(r, invite)).get_json())['data']['credential']
    hello = _HELLO | {'runtime_id': node, 'runtime_options': True, 'detected': ['antigravity'], 'harnesses': []}
    async with r.client.websocket(_WS, headers=_auth(key)) as socket:
        await socket.send_json(hello)
        assert (await socket.receive_json())['type'] == 'runtime.ready'
        assert (await _devices(r))[node]['detected'] == ['antigravity']
        assert not await connected_runners(r.ap, r.ctx, r.ctx, for_dispatch=True)
        assert (await _options(r, node, harness='antigravity')).status_code == 404
    async with r.client.websocket(_WS, headers=_auth(key)) as socket:
        await socket.send_json(hello | {'harnesses': ['antigravity']})
        assert (await socket.receive_json())['type'] == 'runtime.ready'
        (runner,) = await connected_runners(r.ap, r.ctx, r.ctx, for_dispatch=True)
        assert runner.id == f'runtime:{node}/antigravity' and runner.requires_saved_binding
        assert 'Antigravity' in runner.label['en_US']
        assert any(field.get('harness_id') == 'antigravity' for field in runner.config_schema)
        assert (await _options(r, node, harness='antigravity', command='other')).status_code == 400
        request = asyncio.create_task(_options(r, node, harness='antigravity'))
        probe = await asyncio.wait_for(socket.receive_json(), 3)
        assert probe['harness'] == {'id': 'antigravity', 'protocol': 'acp-v1', 'command': 'agy', 'args': ['acp']}
        await _reply_options(socket, probe, {'models': [{'id': 'fast'}], 'current_model': 'fast'})
        assert (await (await request).get_json())['data'] == {
            'providers': [],
            'models': [{'id': 'fast'}],
            'efforts': [],
            'current_model': 'fast',
        }


async def test_pair_cancel_expire_and_validate_input(runtime):
    from langbot.pkg.entity.persistence.apikey import ApiKey
    import datetime as dt

    r = runtime
    for body in [
        {'name': '  '},
        {'name': 'test', 'shared': 'yes'},
        {'name': 'test', 'runtime_id': 'local'},
        {'name': 'a\nb'},
    ]:
        assert (await r.client.post(_MACHINES + '/pair', headers=_auth(r.owner), json=body)).status_code == 400
    invite = await _invite(r)
    await r.client.delete(_MACHINES + '/pair/' + invite['runtime_id'], headers=_auth(r.owner))
    assert (await _exchange(r, invite)).status_code == 403
    assert not await _devices(r)
    invite = await _invite(r)
    async with r.engine.begin() as conn:
        await conn.execute(
            sa.update(ApiKey)
            .where(ApiKey.runtime_id == invite['runtime_id'])
            .values(expires_at=dt.datetime(2000, 1, 1))
        )
    assert (await _exchange(r, invite)).status_code == 403
    assert (await _devices(r))[invite['runtime_id']]['status'] == 'expired'


async def test_personal_selection_and_event_binding_boundaries(runtime):
    from langbot.pkg.agent.runner.runtime_catalog import connected_runners
    from langbot.pkg.agent.runner.runtime_access import authorize_binding, require_runtime_access
    from langbot.pkg.api.authz import PermissionDeniedError, permissions_for_role
    from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
    from langbot.pkg.entity.persistence.agent import Agent
    from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
    from langbot.pkg.entity.persistence.workspace import WorkspaceMembership

    r = runtime
    workspace = r.ctx.workspace_uuid
    invitation = await r.client.post(
        f'/api/v1/workspaces/{workspace}/invitations',
        headers=_auth(r.owner, workspace),
        json={'email': 'other@example.com', 'role': 'developer'},
    )
    accept = await r.client.post(
        '/api/v1/invitations/accept',
        json={
            'token': (await invitation.get_json())['data']['token'],
            'registration': {'email': 'other@example.com', 'password': 'other-password'},
        },
    )
    assert accept.status_code == 200
    member = await r.client.post('/api/v1/user/auth', json={'user': 'other@example.com', 'password': 'other-password'})
    other = (await member.get_json())['data']['token']
    async with r.engine.connect() as conn:
        users = dict(
            (
                await conn.execute(
                    sa.select(WorkspaceMembership.role, WorkspaceMembership.account_uuid).where(
                        WorkspaceMembership.workspace_uuid == workspace
                    )
                )
            ).all()
        )

    def ctx(role):
        return RequestContext(
            r.ctx.instance_uuid,
            r.ctx.placement_generation,
            'req',
            'user_token',
            PrincipalContext(PrincipalType.ACCOUNT, account_uuid=users[role]),
            WorkspaceContext(workspace, None, role, permissions_for_role(role)),
        )

    owner, developer = ctx('owner'), ctx('developer')
    invite = await _invite(r)
    node = invite['runtime_id']
    path = _MACHINES + '/' + node
    runner = f'runtime:{node}/opencode'
    key = (await (await _exchange(r, invite)).get_json())['data']['credential']
    hello = _HELLO | {'runtime_id': node, 'runtime_options': True}
    async with r.client.websocket(_WS, headers=_auth(key)) as socket:
        await socket.send_json(hello)
        assert (await socket.receive_json())['type'] == 'runtime.ready'
        assert not await _devices(r, other)
        assert (await _options(r, node, other)).status_code == 404
        assert (await r.client.patch(path, headers=_auth(r.owner), json={'shared': True})).status_code == 200
        request = asyncio.create_task(_options(r, node, other))
        probe = await asyncio.wait_for(socket.receive_json(), 3)
        assert (await r.client.patch(path, headers=_auth(r.owner), json={'shared': False})).status_code == 200
        await _reply_options(socket, probe, {'providers': ['private']})
        assert (await request).status_code == 404
        assert not await connected_runners(r.ap, r.ctx, developer)
        assert not await connected_runners(r.ap, replace(r.ctx, workspace_uuid='other'), owner)
        assert (await r.client.patch(path, headers=_auth(other), json={'shared': True})).status_code == 404
        assert (await r.client.delete(path, headers=_auth(other))).status_code == 404
        with pytest.raises(PermissionDeniedError):
            await require_runtime_access(r.ap, developer, runner)
        await require_runtime_access(r.ap, owner, runner)
        (descriptor,) = await connected_runners(r.ap, r.ctx, owner)
        assert descriptor.id == runner and 'Developer laptop' in descriptor.label['en_US']
        assert descriptor.requires_saved_binding
        inline = {'authorization': {'processor_type': 'agent', 'processor_id': None}}
        assert not await authorize_binding(r.ap, r.ctx, inline, runner)
        session = {'authorization': {'processor_type': 'agent', 'processor_id': 'my-agent'}}
        assert not await authorize_binding(r.ap, r.ctx, session, runner)
        config = {'runner': {'id': runner}, 'runner_config': {runner: {}}}
        async with r.engine.begin() as conn:
            await conn.execute(
                sa.insert(Agent).values(workspace_uuid=workspace, uuid='my-agent', name='Review', config=config)
            )
            await conn.execute(
                sa.insert(LegacyPipeline).values(
                    workspace_uuid=workspace,
                    uuid='my-chat',
                    name='Chat',
                    description='',
                    for_version='test',
                    stages=[],
                    config={'ai': config},
                )
            )
        assert await authorize_binding(r.ap, r.ctx, session, runner)
        assert not await authorize_binding(r.ap, r.ctx, session, f'runtime:{node}/codex')
        assert not await authorize_binding(r.ap, ExecutionContext.from_request(developer), session, runner)
        session['authorization'].update(processor_type='pipeline', processor_id='my-chat')
        assert await authorize_binding(r.ap, r.ctx, session, runner)
        assert (await r.client.patch(path, headers=_auth(r.owner), json={'shared': True})).status_code == 200
        item = (await _devices(r, other))[node]
        assert item['agents'] == [{'uuid': 'my-agent', 'name': 'Review'}]
        assert item['pipelines'] == [{'uuid': 'my-chat', 'name': 'Chat'}]
        assert not item['manageable'] and not item['mine']
        assert (await r.client.patch(path, headers=_auth(r.owner), json={'shared': False})).status_code == 409
        (shared,) = await connected_runners(r.ap, r.ctx, developer)
        assert shared.id == runner and not shared.requires_saved_binding
        request = asyncio.create_task(_options(r, node, other))
        probe = await asyncio.wait_for(socket.receive_json(), 3)
        await _reply_options(socket, probe, {'providers': ['available']})
        assert (await (await request).get_json())['data']['providers'] == ['available']
        assert await authorize_binding(r.ap, r.ctx, inline, runner)
        assert (await r.client.delete(path, headers=_auth(other))).status_code == 404


async def _device(r, action, body, headers=None):
    return await r.client.post(_MACHINES + '/device/' + action, headers=headers or {}, json=body)


async def _start_device(r):
    response = await _device(r, 'start', {'name': 'Studio'})
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'no-store'
    data = (await response.get_json())['data']
    assert data['verification_uri'] == '/home/runtimes/activate'
    assert data['expires_in'] == 300 and data['interval'] == 2
    return data


async def test_browser_setup_requires_a_person_and_exchanges_once(runtime):
    r = runtime
    data = await _start_device(r)
    browser, cli = {'user_code': data['user_code']}, {'device_code': data['device_code']}
    owner = _auth(r.owner)
    assert not await _devices(r)
    assert (await _device(r, 'inspect', browser)).status_code in (401, 403)
    assert (await _device(r, 'inspect', browser, r.headers)).status_code == 401
    assert (await _device(r, 'poll', {'device_code': data['user_code']})).status_code == 400
    assert (await (await _device(r, 'poll', cli)).get_json())['data'] == {'status': 'pending'}
    preview = (await (await _device(r, 'inspect', browser, owner)).get_json())['data']
    assert 0 < preview.pop('expires_in') <= 300
    assert preview == {'display_code': data['display_code'], 'name': 'Studio'}
    decision = {**browser, 'approve': True}
    assert (await _device(r, 'confirm', decision, r.headers)).status_code == 401
    for change in (
        {'programs': ['gemini']},
        {'shared': 1},
        {'approve': 'true'},
        {'endpoint': 'new'},
        {'workspace_uuid': 'another'},
        {'programs': [{'command': 'bash'}]},
    ):
        assert (await _device(r, 'confirm', {**decision, **change}, owner)).status_code == 400
    confirms = await asyncio.gather(*(_device(r, 'confirm', decision, owner) for _ in range(2)))
    assert sorted(res.status_code for res in confirms) == [200, 400]
    result = (await next(res for res in confirms if res.status_code == 200).get_json())['data']
    assert set(result) == {'status', 'runtime_id'} and result['status'] == 'approved'
    assert (await _device(r, 'inspect', browser, owner)).status_code == 400
    polls = await asyncio.gather(*(_device(r, 'poll', cli) for _ in range(2)))
    outcomes = [(await res.get_json())['data'] for res in polls]
    assert sorted(item['status'] for item in outcomes) == ['approved', 'expired']
    grant = next(item for item in outcomes if item['status'] == 'approved')
    node = grant['runtime_id']
    assert node == result['runtime_id']
    assert set(grant) == {'runtime_id', 'credential', 'workspace_id', 'status'}
    assert grant['workspace_id'] == r.ctx.workspace_uuid
    assert await r.ap.apikey_service.authenticate_api_key(grant['credential']) is None
    assert not (await _devices(r))[node]['shared']
    async with r.client.websocket(_WS, headers=_auth(grant['credential'])) as socket:
        await socket.send_json({**_HELLO, 'runtime_id': node, 'harnesses': ['codex']})
        assert await socket.receive_json() == {'type': 'runtime.ready', 'version': 1}


async def test_browser_setup_denial_revocation_expiry_and_bounds(runtime, monkeypatch):
    from langbot.pkg.api.http.service import runtime_device

    r = runtime
    owner = _auth(r.owner)
    for fields in (
        {'name': ''},
        {'programs': ['custom']},
        {'installable': ['kimi']},
        {'path': 'hidden'},
    ):
        assert (await _device(r, 'start', {'name': 'Test', **fields})).status_code == 400
    data = await _start_device(r)
    decision = {'user_code': data['user_code'], 'approve': False}
    assert (await _device(r, 'confirm', decision, owner)).status_code == 200
    assert not await _devices(r)
    assert (await _device(r, 'confirm', {**decision, 'approve': True}, owner)).status_code == 400
    response = await _device(r, 'poll', {'device_code': data['device_code']})
    assert (await response.get_json())['data'] == {'status': 'denied'}
    data = await _start_device(r)
    decision = {'user_code': data['user_code'], 'approve': True, 'shared': True}
    approved = (await (await _device(r, 'confirm', decision, owner)).get_json())['data']
    assert (await r.client.delete(_MACHINES + '/pair/' + approved['runtime_id'], headers=owner)).status_code == 200
    response = await _device(r, 'poll', {'device_code': data['device_code']})
    assert (await response.get_json())['data'] == {'status': 'expired'}
    monkeypatch.setattr(runtime_device, '_MAX_PER_ADDRESS', 1)
    data = await _start_device(r)
    assert (await _device(r, 'start', {'name': 'Test'})).status_code == 429
    monkeypatch.setattr(runtime_device, 'time', SimpleNamespace(monotonic=lambda: time.monotonic() + 301))
    assert (await _device(r, 'inspect', {'user_code': data['user_code']}, owner)).status_code == 400
    response = await _device(r, 'poll', {'device_code': data['device_code']})
    assert (await response.get_json())['data'] == {'status': 'expired'}


async def test_duplicate_registration_probes_only_an_opted_in_peer(runtime, monkeypatch):
    r = runtime
    async with _connect(r, runtime_probe=True) as old:
        attempt = asyncio.create_task(_rejected(r, r.headers, _HELLO))
        ping = await asyncio.wait_for(old.receive_json(), 3)
        assert ping['type'] == 'runtime.ping'
        await old.send_json({'type': 'runtime.pong', 'request_id': ping['request_id']})
        await asyncio.wait_for(attempt, 3)
        await old.send_json({'type': 'runtime.ping'})
        assert await old.receive_json() == {'type': 'runtime.pong'}
        monkeypatch.setattr('langbot.pkg.agent.runner.runtime_gateway._PROBE_TIMEOUT', 0.2)
        async with _connect(r) as new:
            assert (await old.receive_json())['request_id'] != ping['request_id']
            await new.send_json({'type': 'runtime.ping'})
            assert await new.receive_json() == {'type': 'runtime.pong'}


async def test_stream_reuses_only_fresh_validation_and_completion_checks_again(runtime):
    r = runtime
    async with _connect(r) as socket, _started(r, socket) as (first, stream, _):
        peer = r.api.connections(r.ctx)['desk']
        check = AsyncMock(return_value=True)
        peer.validate = check
        peer.validated_until = 0
        frame = {'type': 'run.event', 'run_id': r.run_id, 'event': {'type': 'message.delta', 'data': {'content': 'a'}}}
        for _ in range(4):
            await socket.send_json(frame)
        await first
        for _ in range(3):
            await anext(stream)
        assert check.await_count == 1
        peer.validated_until = time.monotonic() - 1
        await socket.send_json(frame)
        await anext(stream)
        assert check.await_count == 2
        check.return_value = False
        await socket.send_json({'type': 'run.completed', 'run_id': r.run_id})
        assert (await anext(stream))['type'] == 'run.failed'
        assert not r.api.available(r.ctx)


async def test_peer_limit_rejects_before_dispatch_and_releases_capacity(runtime, monkeypatch):
    r = runtime
    monkeypatch.setattr('langbot.pkg.agent.runner.runtime_gateway._MAX_ACTIVE_RUNS', 1)
    registry = get_session_registry()
    other = str(uuid4())
    await registry.register(other, _RUNNER, None, 'runtime/desk', {}, workspace_id=r.ctx.workspace_uuid)
    try:
        async with _connect(r) as socket:
            async with _started(r, socket):
                with pytest.raises(RunnerExecutionError, match='Runtime busy') as caught:
                    await anext(r.api.run(r.ctx, 'desk', {**r.start, 'run_id': other}, timeout=2))
                assert caught.value.retryable
            assert (await socket.receive_json())['type'] == 'run.cancel'
            assert r.api.active_runs(r.ctx, 'desk') == 0
    finally:
        await registry.unregister(other)
