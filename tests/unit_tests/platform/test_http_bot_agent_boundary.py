from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import quart
import yaml
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events, message
from langbot_plugin.box.client import BoxRuntimeClient
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources
from langbot_plugin.api.proxies.runner.api import RunnerAPIProxy
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

from langbot.pkg.api.http.context import ExecutionContext
from tests.utils.artifact_store import seed_run, _artifact_store  # noqa: F401 -- fixture
from langbot.pkg.agent.runner.execution_context import build_execution_query
from langbot.pkg.agent.runner.platform_tools import (
    build_platform_tool_resources,
    execute_platform_tool,
    freeze_platform_context,
    resolve_agent_platform_tool_names,
    resolve_platform_api_call,
)
from langbot.pkg.agent.runner.run_context import RunContext, run_context
from tests.utils.box import bind_run, make_binding, make_selected_file
from langbot.pkg.agent.runner.output_files import outputs_for
from langbot.pkg.agent.runner.runtime_files import reply_to_event
from langbot.pkg.box.runner import RunnerBoxService
from langbot.pkg.box.service import BoxService
from langbot.pkg.discover.engine import Component
from langbot.pkg.platform.botmgr import RuntimeBot
from langbot.pkg.platform.sources import http_bot_signing as signing
from langbot.pkg.platform.adapters.http_bot.adapter import HttpBotAdapter


def file_reply_api(app, context, session, query):
    """Bridge just the RPC. Check SDK grants and use Core's production delivery path."""
    run_id = outputs_for(query).run_id
    grants = {'run_outputs': True, 'output_reply': True}

    async def call_action(action, data, timeout, **kwargs):
        assert action == PluginToRuntimeAction.CALL_PLATFORM_API
        assert data['run_id'] == run_id
        assert data['action'] == 'send_message' and data['context_tool'] == 'event_reply'
        assert data['params'] == {'message': []}
        result = await reply_to_event(app, context, {**session, 'run_id': run_id}, query, data['file_ids'])
        return {'result': result}

    ctx = SimpleNamespace(
        run_id=run_id,
        resources=AgentResources(),
        context={'available_apis': grants},
        runtime=SimpleNamespace(deadline_at=None),
    )
    return RunnerAPIProxy(ctx, SimpleNamespace(call_action=call_action))


def discovered_adapter():
    relative = 'pkg/platform/adapters/http_bot/manifest.yaml'
    manifest = yaml.safe_load((Path(__file__).parents[3] / 'src/langbot' / relative).read_text())
    adapter_class = Component('builtin', manifest, relative).get_python_component_class()
    assert adapter_class is HttpBotAdapter
    return adapter_class(
        config={'inbound_secret': 'test-only-secret', 'signature_required': True, 'callback_timeout': 1},
        logger=AsyncMock(spec=AbstractEventLogger),
    )


def envelope(bot, adapter, inbound):
    return bot._eba_event_to_agent_envelope(inbound, adapter)


@pytest.mark.asyncio
@pytest.mark.parametrize('signed,size,offload', [(True, 4096, False), (True, 4097, True), (False, 64, True)])
async def test_only_small_verified_bodies_avoid_the_executor(monkeypatch, signed, size, offload):
    adapter = discovered_adapter()
    adapter.config['signature_required'] = signed
    body = b'{"session_id":"sample"}'.ljust(size)
    timestamp, signature = signing.sign(adapter.config['inbound_secret'], body)
    request = SimpleNamespace(
        get_data=AsyncMock(return_value=body),
        headers={signing.HEADER_TIMESTAMP: timestamp, signing.HEADER_SIGNATURE: signature},
    )
    submit = AsyncMock(side_effect=lambda fn, arg: fn(arg))
    monkeypatch.setattr(asyncio, 'to_thread', submit)
    assert await adapter._read_and_verify(request) == ({'session_id': 'sample'}, None)
    if offload:
        submit.assert_awaited_once_with(json.loads, body)
    else:
        submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('size', [4096, 4097])
async def test_nested_json_errors_are_bad_requests_on_both_decode_paths(size, monkeypatch):
    adapter = discovered_adapter()
    body = b'{"nested":[]}'.ljust(size)
    timestamp, signature = signing.sign(adapter.config['inbound_secret'], body)
    request = SimpleNamespace(
        get_data=AsyncMock(return_value=body),
        headers={signing.HEADER_TIMESTAMP: timestamp, signing.HEADER_SIGNATURE: signature},
    )
    async with quart.Quart(__name__).app_context():
        monkeypatch.setattr(json, 'loads', Mock(side_effect=RecursionError))
        data, error = await adapter._read_and_verify(request)
        assert data is None
        assert error[1] == 400


@pytest.mark.asyncio
@pytest.mark.parametrize('session_type', ['person', 'group'])
@pytest.mark.parametrize('mixed', [False, True])
async def test_signed_http_file_reaches_box_and_authorized_agent_reply_reaches_sync(
    tmp_path, monkeypatch, session_type, mixed
):
    async def inline_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(asyncio, 'to_thread', inline_thread)
    adapter = discovered_adapter()
    adapter._enqueue_callback = AsyncMock(side_effect=AssertionError('sync reply must not use callback'))
    bot = object.__new__(RuntimeBot)
    bot.bot_entity = SimpleNamespace(uuid='http-test-bot')
    app = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={'box': {'enabled': True}}),
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter))),
    )
    box = BoxService(app, client=Mock(spec=BoxRuntimeClient))
    box._available = True

    async def write_input(run, target_dir, name, content, digest):
        destination = tmp_path / target_dir.lstrip('/') / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)

    box._transfers.write_input = AsyncMock(side_effect=write_input)
    runner_box = RunnerBoxService(box)
    received = []
    listener_errors = []
    proof = b'HTTP inbound proof survives event conversion'
    image = b'\x89PNG\r\n\x1a\n'

    async def listener(inbound, live_adapter):
        event = envelope(bot, live_adapter, inbound)
        received.append(event)
        query = build_execution_query(
            event,
            [],
            ExecutionContext(
                instance_uuid='instance-test',
                workspace_uuid=event.workspace_id or 'workspace-test',
                placement_generation=1,
            ),
        )
        run_context(query).inputs.prepare(query, event.input)
        bind_run(run_context(query), make_binding('run-test', 'box-test', {}, 'run-test'))
        imported = await runner_box.import_attachments(query, None)
        assert len(imported['items']) == (2 if mixed else 1)
        imported_file = next(item for item in imported['items'] if item['name'] == 'proof.txt')
        assert (tmp_path / imported_file['path'].lstrip('/')).read_bytes() == proof
        assert imported_file['size'] == len(proof)
        if mixed:
            imported_image = next(item for item in imported['items'] if item['type'] == 'Image')
            assert (tmp_path / imported_image['path'].lstrip('/')).read_bytes() == image
        resources, capabilities = build_platform_tool_resources(
            event, resolve_agent_platform_tool_names({}, event.event_type), ['call']
        )
        assert any(tool['tool_name'] == 'event_reply' for tool in resources)
        assert capabilities['supported_apis'] == ['send_message', 'reply_message']
        session = {
            'authorization': {
                'bot_id': event.bot_id,
                'resources': {'tools': resources},
                'platform_context': freeze_platform_context(event),
            }
        }
        chain = message.MessageChain([message.Plain(text=proof.decode())])
        tool, params, rich = resolve_platform_api_call(
            session,
            event.bot_id,
            'send_message',
            {'target_type': session_type, 'target_id': 'proof-session', 'message': chain.model_dump()},
        )
        assert tool == 'event_reply'
        await execute_platform_tool(app, object(), session, tool, params, message_chain=rich)

    async def checked_listener(inbound, live_adapter):
        try:
            await listener(inbound, live_adapter)
        except Exception as error:
            listener_errors.append(error)
            live_adapter.sync_waiters['proof-session'].done.set()

    adapter.register_listener(events.MessageReceivedEvent, checked_listener)
    web = quart.Quart(__name__)

    @web.post('/bots/http-test-bot/sync')
    async def sync():
        return await adapter.handle_unified_webhook('http-test-bot', 'sync', quart.request)

    components = [
        {'type': 'Plain', 'text': 'Read proof.txt and reply with its contents.'},
        {'type': 'File', 'name': 'proof.txt', 'base64': base64.b64encode(proof).decode()},
    ]
    if mixed:
        components.append({'type': 'Image', 'base64': base64.b64encode(image).decode()})
    body = json.dumps({'session_id': 'proof-session', 'session_type': session_type, 'message': components}).encode()
    timestamp, signature = signing.sign('test-only-secret', body)
    client = web.test_client()
    rejected = await client.post('/bots/http-test-bot/sync', data=body)
    assert rejected.status_code == 401
    assert received == []
    response = await asyncio.wait_for(
        client.post(
            '/bots/http-test-bot/sync',
            data=body,
            headers={signing.HEADER_TIMESTAMP: timestamp, signing.HEADER_SIGNATURE: signature},
        ),
        timeout=5,
    )
    assert response.status_code == 200
    if listener_errors:
        raise listener_errors[0]
    data = (await response.get_json())['data']
    assert data['message'] == [{'type': 'Plain', 'text': proof.decode()}]
    assert data['reply_to'].startswith('in_')
    assert len(received) == 1
    adapter._enqueue_callback.assert_not_awaited()
    assert adapter.sync_waiters == {}
    await asyncio.gather(*adapter.inbound_tasks)


@pytest.mark.parametrize('denial', ['bot', 'target', 'grant', 'operation', 'capability'])
def test_live_http_reply_grants_fail_closed(denial):
    adapter = discovered_adapter()
    bot = object.__new__(RuntimeBot)
    bot.bot_entity = SimpleNamespace(uuid='http-test-bot')
    inbound, *_ = adapter._build_event({'session_id': 'proof-session', 'message': [{'type': 'Plain', 'text': 'hi'}]})
    event = envelope(bot, adapter, inbound)
    if denial == 'capability':
        event.delivery.platform_capabilities['supported_apis'] = []
    resources, _ = build_platform_tool_resources(
        event, ['event_reply'], ['detail' if denial == 'operation' else 'call']
    )
    session = {
        'authorization': {
            'bot_id': event.bot_id,
            'resources': {'tools': [] if denial == 'grant' else resources},
            'platform_context': freeze_platform_context(event),
        }
    }
    with pytest.raises(ValueError, match='not authorized'):
        resolve_platform_api_call(
            session,
            'foreign-bot' if denial == 'bot' else event.bot_id,
            'send_message',
            {
                'target_type': 'person',
                'target_id': 'foreign-session' if denial == 'target' else 'proof-session',
                'message': [{'type': 'Plain', 'text': 'reply'}],
            },
        )


@pytest.mark.asyncio
async def test_http_send_without_sync_waiter_preserves_callback_delivery():
    adapter = discovered_adapter()
    adapter._enqueue_callback = AsyncMock()
    chain = message.MessageChain([message.Plain(text='async reply')])
    payload = await adapter.send_message('person', 'async-session', chain)
    adapter._enqueue_callback.assert_awaited_once_with('async-session', payload)
    assert payload['message'] == chain.model_dump()
    assert payload['is_final'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('text_api', 'completion'),
    [('send', 'timely'), ('reply', 'timely'), ('chunk', 'timely')]
    + [('send', case) for case in ('before_deadline', 'after_deadline', 'cancelled', 'export_failed')],
)
async def test_sync_waits_for_authorized_exported_file_after_final_text(
    text_api, completion, artifact_store, monkeypatch
):
    adapter = discovered_adapter()
    adapter._enqueue_callback = AsyncMock(wraps=adapter._enqueue_callback)
    adapter._deliver_callback = AsyncMock()
    bot = object.__new__(RuntimeBot)
    bot.bot_entity = SimpleNamespace(uuid='http-test-bot')
    inbound, session_id, _, message_id = adapter._build_event(
        {'session_id': 'generated-session', 'message': [{'type': 'Plain', 'text': 'generate a file'}]}
    )
    text_sent = asyncio.Event()
    export_allowed = asyncio.Event()
    content = b'generated file bytes'

    # Database/schema setup is not part of the HTTP delivery timing contract.
    context = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)
    app = SimpleNamespace(
        platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter)))
    )
    await artifact_store(app, context)
    await seed_run(app, context, 'generated-run')
    export_started = asyncio.Event()
    file_delivered = asyncio.Event()
    export_failed = asyncio.Event()

    deadline = asyncio.Event()
    deadline_waiting = asyncio.Event()
    if completion == 'before_deadline':
        original_wait_for = asyncio.wait_for

        async def controlled_deadline(awaitable, timeout):
            # Control completion-before-expiry ordering without making database
            # speed a correctness requirement. Other waits retain real watchdogs.
            if getattr(getattr(awaitable, 'cr_code', None), 'co_name', None) != 'wait_for_turn':
                return await original_wait_for(awaitable, timeout)
            assert timeout == 4
            turn = asyncio.create_task(awaitable)
            expiry = asyncio.create_task(deadline.wait())
            deadline_waiting.set()
            try:
                done, _ = await asyncio.wait((turn, expiry), return_when=asyncio.FIRST_COMPLETED)
                if turn in done:
                    return await turn
                raise asyncio.TimeoutError
            finally:
                for task in (turn, expiry):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(turn, expiry, return_exceptions=True)

        monkeypatch.setattr(asyncio, 'wait_for', controlled_deadline)

    async def listener(event, live_adapter):
        text = message.MessageChain([message.Plain(text=content.decode())])
        if text_api == 'send':
            await live_adapter.send_message('person', session_id, text)
        elif text_api == 'reply':
            await live_adapter.reply_message(event, text)
        else:
            await live_adapter.reply_message_chunk(event, None, text, is_final=True)
        text_sent.set()
        await export_allowed.wait()
        agent_event = envelope(bot, live_adapter, event)
        resources, _ = build_platform_tool_resources(agent_event, ['event_reply'], ['call'])
        session = {
            'authorization': {
                'bot_id': agent_event.bot_id,
                'resources': {'tools': resources},
                'platform_context': freeze_platform_context(agent_event),
            }
        }
        query = SimpleNamespace(
            _execution_context=context,
            _run_context=bind_run(RunContext(), make_binding('generated-run', 'box', {}, 'generated-run')),
        )
        box = SimpleNamespace(
            ap=app,
            ATTACHMENT_MAX_FILES=10,
            ATTACHMENT_MAX_TOTAL_BYTES=1000000,
            collect_selected_files=AsyncMock(return_value=[make_selected_file('generated-proof.txt', content)]),
        )
        paths = ['/workspace/generated-proof.txt']
        export_started.set()
        if completion == 'export_failed':
            box.collect_selected_files.side_effect = RuntimeError('private export failure')
        try:
            exported = await RunnerBoxService(box).export_files(query, paths)
        except RuntimeError as error:
            box.collect_selected_files.assert_awaited_once_with(query, paths)
            assert str(error) == 'private export failure'
            export_failed.set()
            raise
        box.collect_selected_files.assert_awaited_once_with(query, paths)
        file_ids = [item['id'] for item in exported['items']]

        await file_reply_api(app, context, session, query).reply_files(file_ids)
        file_delivered.set()

    web = quart.Quart(__name__)
    async with web.app_context():
        request_task = asyncio.create_task(adapter._run_sync(inbound, listener, session_id, message_id))
        try:
            await asyncio.wait_for(text_sent.wait(), timeout=10)
            # The listener is blocked on an explicit export gate, not an arbitrary
            # sleep. Let the collector process the final text before inspecting it.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not request_task.done(), 'Final text must not close the active Agent collector'
            assert not export_started.is_set()
            assert session_id in adapter.sync_waiters
            assert adapter.sync_waiters[session_id].done.is_set()
            listener_tasks = tuple(adapter.inbound_tasks)
            assert listener_tasks and all(not task.done() for task in listener_tasks)

            if completion == 'cancelled':
                request_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request_task
            elif completion == 'after_deadline':
                # Keep the export gate closed beyond the real four-second
                # application deadline. The HTTP response contains only text.
                response, status = await asyncio.wait_for(request_task, timeout=10)
                assert status == 200
                assert (await response.get_json())['data']['message'] == [{'type': 'Plain', 'text': content.decode()}]
                adapter.logger.warning.assert_awaited_once()
            elif completion == 'before_deadline':
                await asyncio.wait_for(deadline_waiting.wait(), timeout=10)
                assert not request_task.done()

            if completion in ('cancelled', 'after_deadline'):
                assert adapter.sync_waiters == {}
                assert all(not task.done() for task in listener_tasks)
                export_allowed.set()
                await asyncio.wait_for(asyncio.gather(*listener_tasks), timeout=10)
                assert file_delivered.is_set()
                adapter._enqueue_callback.assert_awaited_once()
                await asyncio.wait_for(adapter.outbound_states[session_id].queue.join(), timeout=10)
                adapter._deliver_callback.assert_awaited_once()
                delivered = adapter._deliver_callback.await_args.args[0]['message'][0]
            else:
                export_allowed.set()
                if completion == 'before_deadline':
                    # Let the listener finish, then fire expiry while the HTTP
                    # request is still allowed to finish collecting its result.
                    await asyncio.wait_for(asyncio.gather(*listener_tasks), timeout=10)
                    deadline.set()
                response, status = await asyncio.wait_for(request_task, timeout=10)
                assert status == 200
                payload = (await response.get_json())['data']
                assert payload['reply_to'] == message_id
                assert payload['message'][0] == {'type': 'Plain', 'text': content.decode()}
                adapter._enqueue_callback.assert_not_awaited()
                if completion == 'export_failed':
                    assert export_started.is_set()
                    assert export_failed.is_set()
                    assert not file_delivered.is_set()
                    assert len(payload['message']) == 1
                    assert 'private export failure' not in (await response.get_data()).decode()
                    adapter.logger.warning.assert_awaited_once()
                else:
                    assert file_delivered.is_set()
                    assert len(payload['message']) == 2, adapter.logger.mock_calls
                    delivered = payload['message'][1]
            if completion != 'export_failed':
                assert delivered['type'] == 'File'
                assert delivered['name'] == 'generated-proof.txt'
                assert base64.b64decode(delivered['base64'], validate=True) == content
            assert adapter.sync_waiters == {}
            if completion not in ('cancelled', 'after_deadline'):
                assert adapter.outbound_states == {}
            assert not adapter.inbound_tasks
        finally:
            # _run_sync deliberately shields the listener on disconnect. Drain
            # it before the database fixture is torn down, even on assertion failure.
            request_task.cancel()
            await asyncio.gather(request_task, return_exceptions=True)
            await adapter.kill()

    assert adapter.sync_waiters == {}
    assert adapter.outbound_states == {}
    assert not adapter.inbound_tasks


@pytest.mark.asyncio
async def test_sync_still_waits_for_queued_legacy_pipeline_reply():
    adapter = discovered_adapter()
    listener_returned = asyncio.Event()
    inbound, session_id, _, message_id = adapter._build_event(
        {'session_id': 'legacy-session', 'message': [{'type': 'Plain', 'text': 'hi'}]}
    )

    async def listener(event, live_adapter):
        listener_returned.set()

    web = quart.Quart(__name__)
    async with web.app_context():
        request_task = asyncio.create_task(adapter._run_sync(inbound, listener, session_id, message_id))
        await asyncio.wait_for(listener_returned.wait(), timeout=1)
        done, _ = await asyncio.wait({request_task}, timeout=0.03)
        assert not done
        await adapter.reply_message(inbound, message.MessageChain([message.Plain(text='queued reply')]))
        response, status = await asyncio.wait_for(request_task, timeout=1)
        assert status == 200
        assert (await response.get_json())['data']['message'] == [{'type': 'Plain', 'text': 'queued reply'}]


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_request', [False, True])
async def test_sync_timeout_or_disconnect_does_not_cancel_active_listener(cancel_request):
    adapter = discovered_adapter()
    adapter.config['callback_timeout'] = 0 if not cancel_request else 1
    adapter._enqueue_callback = AsyncMock()
    listener_started = asyncio.Event()
    finish = asyncio.Event()
    inbound, session_id, _, message_id = adapter._build_event(
        {'session_id': 'slow-session', 'message': [{'type': 'Plain', 'text': 'hi'}]}
    )

    async def listener(event, live_adapter):
        await live_adapter.send_message('person', session_id, message.MessageChain([message.Plain(text='text')]))
        listener_started.set()
        await finish.wait()
        await live_adapter.send_message('person', session_id, message.MessageChain([message.Plain(text='late')]))

    web = quart.Quart(__name__)
    async with web.app_context():
        request_task = asyncio.create_task(adapter._run_sync(inbound, listener, session_id, message_id))
        await asyncio.wait_for(listener_started.wait(), timeout=1)
        tasks = tuple(adapter.inbound_tasks)
        if cancel_request:
            await asyncio.sleep(0)
            request_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request_task
        else:
            _, status = await asyncio.wait_for(request_task, timeout=1)
            assert status == 200
        assert adapter.sync_waiters == {}
        assert tasks and all(not task.done() for task in tasks)
        finish.set()
        await asyncio.gather(*tasks)
    adapter._enqueue_callback.assert_awaited_once()


@pytest.mark.asyncio
async def test_sync_listener_failure_after_reply_returns_partial_without_leaking_error():
    adapter = discovered_adapter()
    inbound, session_id, _, message_id = adapter._build_event(
        {'session_id': 'failed-session', 'message': [{'type': 'Plain', 'text': 'hi'}]}
    )

    async def listener(event, live_adapter):
        await live_adapter.send_message('person', session_id, message.MessageChain([message.Plain(text='text')]))
        raise RuntimeError('private failure detail')

    web = quart.Quart(__name__)
    async with web.app_context():
        response, status = await asyncio.wait_for(adapter._run_sync(inbound, listener, session_id, message_id), 1)
        assert status == 200
        assert 'private failure detail' not in (await response.get_data()).decode()
    assert adapter.sync_waiters == {}
    adapter.logger.warning.assert_awaited_once()
