"""Exercise LINE's management and public ingress routes with the real runtime on loopback."""

import asyncio
import json
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
import sqlalchemy as sa
import yaml
from hypercorn.asyncio import serve
from hypercorn.config import Config
from linebot.v3.messaging import MessagingApi

from langbot.pkg.agent.runner.transcript_store import TranscriptStore
from langbot.pkg.api.application import ApplicationAPIException
from langbot.pkg.api.authz import Permission
from langbot.pkg.api.context import PrincipalType
from langbot.pkg.api.http.controller.groups.webhooks import WebhookRouterGroup
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.discover.engine import Component
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
from langbot.pkg.message_policy.manager import MessagePolicyManager, ROUTE_VARIABLE
from langbot.pkg.message_policy.schema import neutral_policy
from langbot.pkg.persistence.session_summary_contract import conversation_scope
from langbot.pkg.pipeline.aggregator import MessageAggregator
from langbot.pkg.pipeline.pool import QueryPool, get_query_execution_context
from langbot.pkg.pipeline.preproc.preproc import PreProcessor
from langbot.pkg.platform.botmgr import PlatformManager, RuntimeBot
from langbot.pkg.provider.session.sessionmgr import SessionManager
from langbot_plugin.api.entities.builtin.platform import message
from langbot_plugin.api.entities.builtin.provider.message import Message
from tests.integration.api.test_application_foundation import context
from tests.integration.api.test_pipeline_bot_write_validation import write_foundation, writes  # noqa: F401
from tests.unit_tests.platform.test_line_eba_adapter import message_event, sign, webhook_body


BOTS = '/api/v1/platform/bots'
SECRET = 'synthetic-line-channel-secret'
TOKEN = 'synthetic-line-channel-token'
ACCOUNT_ID = 'U-line-account'
PERSON = {'type': 'user', 'userId': 'U-line-user'}
GROUP = {'type': 'group', 'groupId': 'C-line-group', 'userId': 'U-line-user'}
PLATFORM_PATH = Path(__file__).resolve().parents[3] / 'src/langbot/pkg/platform'
CONFIG = {
    'channel_access_token': TOKEN,
    'channel_secret': SECRET,
    'bot_account_id': ACCOUNT_ID,
    'webhook_url': '',
}


@pytest.fixture
async def line_stack(writes, monkeypatch):  # noqa: F811
    api, ap, engine, client, _ = writes
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(
            sa.insert(Workspace).values(
                uuid='workspace-b',
                instance_uuid='foundation-instance',
                name='Test B',
                slug='test-b',
                source='cloud_projection',
            )
        )
        await connection.execute(
            sa.insert(WorkspaceExecutionState).values(
                workspace_uuid='workspace-b',
                instance_uuid='foundation-instance',
                active_generation=1,
                source='cloud',
            )
        )

    def resolve_workspace(account, requested_workspace):
        return SimpleNamespace(
            workspace=SimpleNamespace(uuid=requested_workspace or 'workspace-a'),
            membership=SimpleNamespace(
                uuid=account, role='viewer' if account == 'viewer' else 'owner', projection_revision=1
            ),
            execution=SimpleNamespace(instance_uuid='foundation-instance', placement_generation=1),
        )

    ap.user_service.get_authenticated_account.side_effect = lambda token: SimpleNamespace(
        uuid=token, user=f'{token}@example.test'
    )
    ap.workspace_collaboration_service.resolve_account_workspace.side_effect = resolve_workspace
    ap.instance_config.data.update(
        api={'webhook_prefix': 'https://public.example.test'},
        concurrency={'session': 1},
    )
    ap.application_api = api
    ap.platform_mgr = PlatformManager(ap)
    manifests = []
    for path in (PLATFORM_PATH / 'sources/line.yaml', PLATFORM_PATH / 'adapters/line/manifest.yaml'):
        manifest = yaml.safe_load(path.read_text(encoding='utf-8'))
        manifests.append(Component('langbot', manifest, f'pkg/platform/{path.relative_to(PLATFORM_PATH)}'))
    ap.discover = SimpleNamespace(get_components_by_kind=lambda kind: manifests)
    ap.platform_mgr.adapter_components = manifests
    ap.event_loop = asyncio.get_running_loop()
    ap.task_mgr = AsyncTaskManager(ap)
    ap.sess_mgr = SessionManager(ap)
    ap.query_pool = QueryPool()
    ap.msg_aggregator = MessageAggregator(ap)
    ap.message_policy_mgr = MessagePolicyManager(ap)
    ap.monitoring_service = MonitoringService(ap)
    ap.plugin_connector = SimpleNamespace(
        emit_event=AsyncMock(
            side_effect=lambda payload, plugins: SimpleNamespace(event=payload, is_prevented_default=lambda: False)
        )
    )

    replies = []

    def record_reply(messaging_api, request):
        replies.append(
            (
                messaging_api.api_client.configuration.access_token,
                request.reply_token,
                [part.text for part in request.messages],
            )
        )

    monkeypatch.setattr(MessagingApi, 'reply_message', record_reply)
    monkeypatch.setattr(MessagingApi, 'reply_message_with_http_info', record_reply)
    await WebhookRouterGroup(ap, client.app).initialize()
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    port = listener.getsockname()[1]
    config = Config()
    config.bind = [f'fd://{listener.detach()}']
    shutdown = asyncio.Event()
    server = asyncio.create_task(serve(client.app, config, shutdown_trigger=shutdown.wait))
    try:
        async with aiohttp.ClientSession(
            base_url=f'http://127.0.0.1:{port}', timeout=aiohttp.ClientTimeout(total=15)
        ) as session:
            yield api, ap, engine, session, replies
    finally:
        shutdown.set()
        await server
        await ap.platform_mgr.shutdown()


async def management(client, method, path, *, role='owner', workspace='workspace-a', **kwargs):
    headers = {'Authorization': f'Bearer {role}', 'X-Workspace-Id': workspace}
    async with client.request(method, path, headers=headers, **kwargs) as response:
        return response.status, await response.json()


async def create_line(client, *, enabled=True, config=None):
    policy = neutral_policy()
    policy['output']['misc']['quote-origin'] = True
    status, body = await management(
        client,
        'POST',
        BOTS,
        json={
            'name': 'Legacy LINE',
            'description': 'Keep the same bot',
            'adapter': 'LINE',
            'adapter_config': CONFIG if config is None else config,
            'enable': enabled,
            'event_bindings': [
                {
                    'id': 'group-route',
                    'event_pattern': 'message.received',
                    'target_type': 'pipeline',
                    'target_uuid': 'pipeline-a',
                    'filters': [{'field': 'chat_id', 'operator': 'eq', 'value': GROUP['groupId']}],
                },
                {
                    'id': 'fallback-route',
                    'event_pattern': 'message.received',
                    'target_type': 'pipeline',
                    'target_uuid': 'pipeline-a',
                },
            ],
            'message_policy': policy,
            'command_settings': {'enabled': False, 'prefixes': ['!'], 'processors': []},
        },
    )
    assert status == 200, body
    return body['data']['uuid']


async def stored_bot(engine, uuid):
    async with engine.connect() as connection:
        return dict((await connection.execute(sa.select(Bot).where(Bot.uuid == uuid))).mappings().one())


async def bot_detail(client, uuid):
    status, body = await management(client, 'GET', f'{BOTS}/{uuid}')
    assert status == 200, body
    return body['data']['bot']


async def upgrade(client, uuid, expected_updated_at, **kwargs):
    return await management(
        client,
        'POST',
        f'{BOTS}/{uuid}/upgrade-line',
        json={'expected_updated_at': expected_updated_at},
        **kwargs,
    )


async def callback(client, path, raw_body, signature):
    headers = {'Content-Type': 'application/json'}
    if signature is not None:
        headers['X-Line-Signature'] = signature
    async with client.post(path, data=raw_body, headers=headers) as response:
        await response.read()
        return response.status


async def run_line_turn(ap, client, runtime, source, turn, *, mixed_reply=False):
    body = webhook_body(
        {
            **message_event(
                text=turn,
                source=source,
                reply_token=f'reply-{turn}',
                message={'id': turn, 'type': 'text', 'text': turn, 'quoteToken': 'quote-id'},
            ),
            'webhookEventId': f'event-{turn}',
        }
    )
    path = f'/bots/{runtime.bot_entity.uuid}'
    assert await callback(client, path, body, None) == 400
    assert await callback(client, path, body, sign(body, 'incorrect-secret')) == 400
    assert not ap.query_pool.queries
    assert await callback(client, path, body, sign(body, SECRET)) == 200
    tasks = getattr(runtime.adapter, 'background_tasks', getattr(runtime.adapter, '_background_tasks', ()))
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
    assert len(ap.query_pool.queries) == 1, [log.text for log in runtime.logger.logs]
    query = ap.query_pool.queries[0]
    assert query.pipeline_uuid == 'pipeline-a'
    assert query.launcher_id == (source.get('groupId') or source['userId'])
    assert query.sender_id == source['userId']
    assert query.variables[ROUTE_VARIABLE] == ('group-route' if source == GROUP else 'fallback-route')
    assert str(query.message_chain) == turn

    query.pipeline_config = {'ai': {'runner': {'id': 'test-runner'}}, 'trigger': {}}
    await PreProcessor(ap).process(query, 'PreProcessor')
    session = await ap.sess_mgr.get_session(query)
    conversation = session.using_conversation
    previous_messages = [item.content for item in query.messages]
    # Substitute a deterministic model response at the pipeline consumer boundary.
    conversation.messages.append(Message(role='user', content=turn))
    answer = f'test answer to {turn}'
    conversation.messages.append(Message(role='assistant', content=answer))
    reply = message.MessageChain([message.Plain(text=answer)])
    if mixed_reply:
        reply.append(message.Voice(base64='data:audio/mpeg;base64,ZXhhbXBsZQ=='))
    await query.adapter.reply_message(query.message_event, reply)
    await ap.monitoring_service.record_message(
        get_query_execution_context(query),
        bot_id=query.bot_uuid,
        bot_name=runtime.bot_entity.name,
        pipeline_id=query.pipeline_uuid,
        pipeline_name='Original',
        message_content=turn,
        session_id=conversation_scope(query),
        platform=runtime.bot_entity.adapter,
    )
    await ap.query_pool.remove_query(query)
    return session, conversation, previous_messages


@pytest.mark.asyncio
async def test_upgrade_keeps_line_ingress_routes_replies_and_history(line_stack):
    _, ap, engine, client, replies = line_stack
    uuid = await create_line(client)
    original = await stored_bot(engine, uuid)
    detail_before = await bot_detail(client, uuid)
    assert detail_before['adapter_runtime_values']['webhook_url'] == f'/bots/{uuid}'
    legacy = await ap.platform_mgr.get_bot_by_uuid(context(), uuid)
    assert legacy.bot_entity.adapter == 'LINE'
    person, old_conversation, previous = await run_line_turn(
        ap, client, legacy, PERSON, 'before-person', mixed_reply=True
    )
    assert previous == []
    old_conversation.uuid = 'external-conversation-id'
    transcript = TranscriptStore(engine)
    await transcript.append_transcript(
        None,
        'before-runner-turn',
        old_conversation.uuid,
        'assistant',
        bot_id=uuid,
        workspace_id='workspace-a',
        content='Persisted Runner turn',
    )
    _, same_conversation, previous = await run_line_turn(ap, client, legacy, PERSON, 'before-person-2')
    assert old_conversation is same_conversation
    assert previous == ['Persisted Runner turn']
    group, _, previous = await run_line_turn(ap, client, legacy, GROUP, 'before-group')
    assert previous == []

    status, body = await upgrade(client, uuid, detail_before['updated_at'])
    assert status == 200, body
    assert body['data'] == {'uuid': uuid, 'adapter': 'line-omni', 'enabled': True, 'status': 'upgraded'}
    assert SECRET not in json.dumps(body) and TOKEN not in json.dumps(body)
    current = await stored_bot(engine, uuid)
    assert original['line_legacy_upgraded'] is False and current['line_legacy_upgraded'] is True
    mutable_on_upgrade = {'updated_at', 'adapter', 'line_legacy_upgraded'}
    assert {k: v for k, v in current.items() if k not in mutable_on_upgrade} == {
        k: v for k, v in original.items() if k not in mutable_on_upgrade
    }
    detail_after = await bot_detail(client, uuid)
    for key in ('webhook_url', 'webhook_full_url', 'extra_webhook_full_url'):
        assert detail_after['adapter_runtime_values'][key] == detail_before['adapter_runtime_values'][key]

    omni = await ap.platform_mgr.get_bot_by_uuid(context(), uuid)
    assert omni is not legacy and omni.bot_entity.adapter == 'line-omni'
    assert person.using_conversation is None and group.using_conversation is None
    person_after, new_conversation, previous = await run_line_turn(
        ap, client, omni, PERSON, 'after-person', mixed_reply=True
    )
    assert person_after is person and new_conversation is not old_conversation
    assert previous == []
    group_after, _, previous = await run_line_turn(ap, client, omni, GROUP, 'after-group')
    assert group_after is group and previous == []

    turns = ('before-person', 'before-person-2', 'before-group', 'after-person', 'after-group')
    assert replies == [(TOKEN, f'reply-{turn}', [f'test answer to {turn}']) for turn in turns]
    history, total = await ap.monitoring_service.get_messages(context(), bot_ids=[uuid])
    assert total == len(turns)
    assert {row['message_content'] for row in history} == set(turns)
    assert {row['bot_id'] for row in history} == {uuid}
    assert {row['session_id'] for row in history} == {'person_U-line-user', 'groupmember_12_C-line-group_U-line-user'}
    assert (await ap.monitoring_service.get_messages(context('workspace-b'), bot_ids=[uuid]))[1] == 0
    runner_history = await transcript.get_legacy_provider_messages(
        old_conversation.uuid,
        bot_id=uuid,
        workspace_id='workspace-a',
    )
    assert [entry.content for entry in runner_history] == ['Persisted Runner turn']


@pytest.mark.asyncio
async def test_upgrade_is_scoped_versioned_and_idempotent_for_disabled_bot(line_stack):
    api, ap, engine, client, _ = line_stack
    operation = api.operation('bot.line.upgrade')
    assert operation.permission == Permission.RESOURCE_MANAGE
    assert operation.principals == {PrincipalType.ACCOUNT, PrincipalType.API_KEY}
    uuid = await create_line(client, enabled=False)
    original = await stored_bot(engine, uuid)
    detail = await bot_detail(client, uuid)
    version = detail['updated_at']

    status, _ = await upgrade(client, uuid, version, role='viewer')
    assert status == 403
    status, body = await upgrade(client, uuid, version, workspace='workspace-b')
    assert status == 404, body
    with pytest.raises(ApplicationAPIException) as denied:
        await api.execute(
            'bot.line.upgrade',
            context(permissions={Permission.RESOURCE_VIEW}),
            {'bot_uuid': uuid, 'expected_updated_at': version},
        )
    assert denied.value.error.status_code == 403
    status, _ = await management(
        client,
        'POST',
        f'{BOTS}/{uuid}/upgrade-line',
        json={'expected_updated_at': version, 'adapter_config': {'channel_secret': 'supplied-secret'}},
    )
    assert status == 400
    assert await stored_bot(engine, uuid) == original

    status, body = await management(client, 'PUT', f'{BOTS}/{uuid}', json={'description': 'Recent edit'})
    assert status == 200, body
    status, body = await upgrade(client, uuid, version)
    assert status == 409 and body['code'] == 'bot_changed'
    version = (await bot_detail(client, uuid))['updated_at']
    responses = await asyncio.gather(upgrade(client, uuid, version), upgrade(client, uuid, version))
    assert all(status == 200 for status, _ in responses), responses
    assert {body['data']['status'] for _, body in responses} == {'upgraded', 'already_upgraded'}
    assert all(body['data']['enabled'] is False for _, body in responses)
    result = await stored_bot(engine, uuid)
    assert result['adapter'] == 'line-omni' and not result['enable']
    status, body = await management(
        client,
        'PUT',
        f'{BOTS}/{uuid}',
        json={'adapter': 'LINE', 'expected_adapter': 'LINE', 'adapter_config': CONFIG, 'name': 'Stale form'},
    )
    assert status == 409 and body['code'] == 'bot_changed'
    assert await stored_bot(engine, uuid) == result
    assert result['description'] == 'Recent edit' and result['adapter_config'] == CONFIG
    assert await ap.platform_mgr.get_bot_by_uuid(context(), uuid) is None
    probe = webhook_body()
    assert await callback(client, f'/bots/{uuid}', probe, sign(probe, SECRET)) == 404

    # The ordinary update route still performs an intentional platform switch.
    http_config = {'inbound_secret': 'synthetic-http-secret'}
    status, body = await management(
        client,
        'PUT',
        f'{BOTS}/{uuid}',
        json={'adapter': 'http_bot', 'expected_adapter': 'line-omni', 'adapter_config': http_config},
    )
    assert status == 200, body
    switched = await stored_bot(engine, uuid)
    assert switched['adapter'] == 'http_bot' and switched['adapter_config'] == http_config
    status, body = await upgrade(client, uuid, (await bot_detail(client, uuid))['updated_at'])
    assert status == 409 and body['code'] == 'invalid_line_upgrade_source'
    assert await stored_bot(engine, uuid) == switched


@pytest.mark.asyncio
async def test_an_old_open_line_form_cannot_overwrite_an_upgraded_bot(line_stack):
    _, ap, engine, client, _ = line_stack
    uuid = await create_line(client)
    detail = await bot_detail(client, uuid)
    old_form = {
        field: detail[field]
        for field in (
            'uuid',
            'name',
            'description',
            'enable',
            'adapter',
            'adapter_config',
            'event_bindings',
            'plugin_processors',
            'command_settings',
            'message_policy',
        )
    }
    old_form['description'] = 'Edited in the old tab'
    status, body = await upgrade(client, uuid, detail['updated_at'])
    assert status == 200, body
    upgraded = await stored_bot(engine, uuid)
    runtime = await ap.platform_mgr.get_bot_by_uuid(context(), uuid)

    status, body = await management(client, 'PUT', f'{BOTS}/{uuid}', json=old_form)
    assert status == 409 and body['code'] == 'bot_changed', body
    assert await stored_bot(engine, uuid) == upgraded
    assert await ap.platform_mgr.get_bot_by_uuid(context(), uuid) is runtime

    # Even a stale tab that selected the new adapter cannot replace the stored configuration.
    same_adapter = {**old_form, 'adapter': 'line-omni', 'adapter_config': {}}
    status, body = await management(client, 'PUT', f'{BOTS}/{uuid}', json=same_adapter)
    assert status == 409 and body['code'] == 'bot_changed', body
    assert await stored_bot(engine, uuid) == upgraded

    # A fresh tab can intentionally switch platforms using the ordinary editor.
    status, body = await management(client, 'PUT', f'{BOTS}/{uuid}', json={**old_form, 'expected_adapter': 'line-omni'})
    assert status == 200, body
    assert (await stored_bot(engine, uuid))['adapter'] == 'LINE'
    assert (await ap.platform_mgr.get_bot_by_uuid(context(), uuid)).bot_entity.adapter == 'LINE'


@pytest.mark.asyncio
async def test_invalid_saved_config_is_rejected_before_switch(line_stack):
    _, ap, engine, client, _ = line_stack
    uuid = await create_line(client, config={**CONFIG, 'channel_access_token': ''})
    legacy = await ap.platform_mgr.get_bot_by_uuid(context(), uuid)
    detail = await bot_detail(client, uuid)
    original = await stored_bot(engine, uuid)
    status, body = await upgrade(client, uuid, detail['updated_at'])
    assert status == 400 and body['code'] == 'invalid_line_upgrade_config'
    assert SECRET not in json.dumps(body)
    assert await stored_bot(engine, uuid) == original
    assert await ap.platform_mgr.get_bot_by_uuid(context(), uuid) is legacy


@pytest.mark.asyncio
@pytest.mark.parametrize('restore_runtime', [True, False])
async def test_apply_failure_reports_actual_restore_outcome(line_stack, monkeypatch, caplog, restore_runtime):
    _, ap, engine, client, replies = line_stack
    uuid = await create_line(client)
    original = await stored_bot(engine, uuid)
    detail = await bot_detail(client, uuid)
    run = RuntimeBot.run
    load_bot = ap.platform_mgr.load_bot

    async def failing_run(runtime):
        if runtime.bot_entity.adapter == 'line-omni':
            raise RuntimeError(f'platform launch failed with {TOKEN} and {SECRET}')
        await run(runtime)

    async def failing_restore(ctx, bot, **kwargs):
        if bot['adapter'] == 'LINE':
            raise RuntimeError(f'platform restore failed with {TOKEN} and {SECRET}')
        return await load_bot(ctx, bot, **kwargs)

    monkeypatch.setattr(RuntimeBot, 'run', failing_run)
    if not restore_runtime:
        monkeypatch.setattr(ap.platform_mgr, 'load_bot', failing_restore)
    status, body = await upgrade(client, uuid, detail['updated_at'])
    assert status == 503 and body['code'] == 'line_upgrade_failed', body
    assert body['data']['configuration_restored'] is True
    assert body['data']['runtime_restored'] is restore_runtime
    assert all(value not in json.dumps(body) + caplog.text for value in (TOKEN, SECRET))
    restored = await stored_bot(engine, uuid)
    assert {k: v for k, v in restored.items() if k != 'updated_at'} == {
        k: v for k, v in original.items() if k != 'updated_at'
    }
    runtime = await ap.platform_mgr.get_bot_by_uuid(context(), uuid)
    if restore_runtime:
        assert runtime.bot_entity.adapter == 'LINE'
        await run_line_turn(ap, client, runtime, PERSON, 'after-restore')
        assert replies == [(TOKEN, 'reply-after-restore', ['test answer to after-restore'])]
    else:
        assert runtime is None
        probe = webhook_body()
        assert await callback(client, f'/bots/{uuid}', probe, sign(probe, SECRET)) == 404

    status, body = await upgrade(client, uuid, detail['updated_at'])
    assert status == 409 and body['code'] == 'bot_changed', body
    current = await bot_detail(client, uuid)
    assert current['updated_at'] != detail['updated_at']
    monkeypatch.setattr(RuntimeBot, 'run', run)
    monkeypatch.setattr(ap.platform_mgr, 'load_bot', load_bot)
    status, body = await upgrade(client, uuid, current['updated_at'])
    assert status == 200 and body['data']['status'] == 'upgraded', body
    assert (await ap.platform_mgr.get_bot_by_uuid(context(), uuid)).bot_entity.adapter == 'line-omni'


@pytest.mark.asyncio
async def test_form_revision_protects_the_concurrent_edit_after_full_rollback(line_stack, monkeypatch):
    _, _, engine, client, _ = line_stack
    uuid = await create_line(client)
    path = f'{BOTS}/{uuid}'
    visible = await bot_detail(client, uuid)
    run = RuntimeBot.run

    async def fail_new(runtime):
        if runtime.bot_entity.adapter == 'line-omni':
            raise RuntimeError('synthetic startup failure')
        await run(runtime)

    with monkeypatch.context() as fault:
        fault.setattr(RuntimeBot, 'run', fail_new)
        status, body = await upgrade(client, uuid, visible['updated_at'])
    assert status == 503 and body['data'] == {'configuration_restored': True, 'runtime_restored': True}, body
    restored = await bot_detail(client, uuid)
    other_config = {**visible['adapter_config'], 'channel_access_token': 'new-token-from-other-editor'}
    status, body = await management(
        client,
        'PUT',
        path,
        json={'name': 'Other editor', 'adapter_config': other_config, 'expected_updated_at': restored['updated_at']},
    )
    assert status == 200, body
    newer = await bot_detail(client, uuid)
    saved = await stored_bot(engine, uuid)

    stale_form = {
        'expected_adapter': 'LINE',
        'expected_updated_at': visible['updated_at'],
        'adapter': 'LINE',
        'name': visible['name'],
        'adapter_config': {**visible['adapter_config'], 'channel_secret': 'new-secret-from-old-tab'},
    }
    status, body = await management(client, 'PUT', path, json=stale_form)
    assert status == 409 and body['code'] == 'bot_changed', body
    assert await stored_bot(engine, uuid) == saved

    fresh_form = {
        **stale_form,
        'expected_updated_at': newer['updated_at'],
        'name': newer['name'],
        'adapter_config': {**newer['adapter_config'], 'channel_secret': 'new-secret-from-fresh-tab'},
    }
    status, body = await management(client, 'PUT', path, json=fresh_form)
    assert status == 200, body
    saved = await stored_bot(engine, uuid)
    assert saved['name'] == 'Other editor'
    assert saved['adapter_config'] == {**other_config, 'channel_secret': 'new-secret-from-fresh-tab'}


@pytest.mark.asyncio
async def test_form_revision_is_compared_again_at_the_database_write(line_stack, monkeypatch):
    _, ap, engine, client, _ = line_stack
    uuid = await create_line(client, enabled=False)
    visible = await bot_detail(client, uuid)
    prepare = ap.bot_service._prepare_bot_data

    async def save_other_editor_then_prepare(*args, **kwargs):
        # Simulate a separate writer updating the row after the version read.
        async with engine.begin() as conn:
            await conn.execute(sa.update(Bot).where(Bot.uuid == uuid).values(description='Saved by another writer'))
        return await prepare(*args, **kwargs)

    monkeypatch.setattr(ap.bot_service, '_prepare_bot_data', save_other_editor_then_prepare)
    status, body = await management(
        client,
        'PUT',
        f'{BOTS}/{uuid}',
        json={'description': 'Old form', 'expected_updated_at': visible['updated_at']},
    )
    assert status == 409 and body['code'] == 'bot_changed', body
    assert (await stored_bot(engine, uuid))['description'] == 'Saved by another writer'


@pytest.mark.asyncio
async def test_concurrent_edit_waits_for_failed_switch_and_is_saved_after_restore(line_stack, monkeypatch):
    _, ap, engine, client, _ = line_stack
    uuid = await create_line(client)
    detail = await bot_detail(client, uuid)
    candidate_starting = asyncio.Event()
    finish_attempt = asyncio.Event()
    edit_entered = asyncio.Event()
    run = RuntimeBot.run
    update = ap.bot_service.update_bot

    async def failing_run(runtime):
        if runtime.bot_entity.adapter == 'line-omni':
            candidate_starting.set()
            await finish_attempt.wait()
            raise RuntimeError('LINE runtime could not start')
        await run(runtime)

    async def track_edit(ctx, bot_uuid, bot_data):
        edit_entered.set()
        return await update(ctx, bot_uuid, bot_data)

    monkeypatch.setattr(RuntimeBot, 'run', failing_run)
    monkeypatch.setattr(ap.bot_service, 'update_bot', track_edit)
    async with asyncio.TaskGroup() as tasks:
        switching = tasks.create_task(upgrade(client, uuid, detail['updated_at']))
        try:
            await asyncio.wait_for(candidate_starting.wait(), timeout=5)
            editing = tasks.create_task(
                management(client, 'PUT', f'{BOTS}/{uuid}', json={'description': 'Concurrent edit'})
            )
            await asyncio.wait_for(edit_entered.wait(), timeout=5)
            assert not editing.done()
        finally:
            finish_attempt.set()
    status, body = switching.result()
    assert status == 503 and body['data']['runtime_restored'] is True
    assert editing.result()[0] == 200
    stored = await stored_bot(engine, uuid)
    assert stored['adapter'] == 'LINE'
    assert stored['description'] == 'Concurrent edit'
    assert (await ap.platform_mgr.get_bot_by_uuid(context(), uuid)).bot_entity.adapter == 'LINE'


@pytest.mark.asyncio
async def test_cancelled_workspace_operation_restores_previous_configuration(line_stack, monkeypatch):
    api, ap, engine, client, _ = line_stack
    uuid = await create_line(client)
    detail = await bot_detail(client, uuid)
    candidate_starting = asyncio.Event()
    run = RuntimeBot.run

    async def suspended_run(runtime):
        if runtime.bot_entity.adapter == 'line-omni':
            candidate_starting.set()
            await asyncio.Event().wait()
        await run(runtime)

    monkeypatch.setattr(RuntimeBot, 'run', suspended_run)
    operation = asyncio.create_task(
        api.execute('bot.line.upgrade', context(), {'bot_uuid': uuid, 'expected_updated_at': detail['updated_at']})
    )
    try:
        await asyncio.wait_for(candidate_starting.wait(), timeout=5)
    finally:
        operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert (await stored_bot(engine, uuid))['adapter'] == 'LINE'
    assert (await ap.platform_mgr.get_bot_by_uuid(context(), uuid)).bot_entity.adapter == 'LINE'
