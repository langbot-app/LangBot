"""Offline WhatsApp webhook and reply contract, with a loopback Graph API."""

import asyncio
import hashlib
import hmac
import json
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, test_utils, web
from quart import Quart

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.controller.groups.webhooks import WebhookRouterGroup
from langbot.pkg.pipeline.aggregator import MessageAggregator
from langbot.pkg.pipeline.pool import QueryPool
from langbot.pkg.platform.adapters.whatsapp import client as graph
from langbot.pkg.platform.adapters.whatsapp.adapter import WhatsAppAdapter
from langbot.pkg.platform.botmgr import PlatformManager
from langbot_plugin.api.entities.context import EventContext
from tests.factories import FakeApp, text_chain

BOT_UUID = '10000000-0000-0000-0000-000000000001'
CONFIG = {
    'phone_number_id': '12345',
    'waba_id': '54321',
    'access_token': 'test-access',
    'verify_token': 'test-verify',
    'app_secret': 'test-secret',
    'graph_api_version': 'v27.0',
}


@pytest.fixture
async def bot():
    context = ExecutionContext(instance_uuid='instance', workspace_uuid='workspace', placement_generation=1)
    ap = FakeApp(workspace_service=AsyncMock(), pipeline_mgr=AsyncMock(), query_pool=QueryPool(), telemetry=None)
    ap.platform_mgr = PlatformManager(ap)
    ap.platform_mgr.adapter_dict['whatsapp-omni'] = WhatsAppAdapter
    ap.msg_aggregator = MessageAggregator(ap)
    ap.plugin_connector.emit_event.side_effect = lambda event, plugins: EventContext.from_event(event)
    runtime = await ap.platform_mgr.load_bot(
        context,
        {
            'uuid': BOT_UUID,
            'workspace_uuid': context.workspace_uuid,
            'name': 'WhatsApp test',
            'enable': True,
            'adapter': 'whatsapp-omni',
            'adapter_config': CONFIG,
            'command_settings': {'enabled': False},
            'event_bindings': [
                {
                    'id': kind,
                    'event_pattern': 'message.received',
                    'filters': [{'field': 'chat_type', 'value': kind}],
                    'target_type': 'pipeline',
                    'target_uuid': f'{kind}-chat',
                    'policy': {'output': {'misc': {'quote-origin': kind == 'group'}}},
                }
                for kind in ('person', 'group')
            ],
        },
    )
    try:
        yield runtime
    finally:
        await runtime.shutdown()


@pytest.fixture
async def graph_requests(monkeypatch):
    sent = []

    async def receive_reply(request):
        sent.append((request.headers.get('Authorization'), await request.json()))
        return web.json_response({'messages': [{'id': f'wamid.out.{len(sent)}'}]})

    api = web.Application()
    api.router.add_post('/v27.0/12345/messages', receive_reply)
    async with test_utils.TestServer(api) as server, ClientSession() as session:
        monkeypatch.setattr(graph, 'GRAPH_API_BASE_URL', str(server.make_url('/')).rstrip('/'))
        monkeypatch.setattr(graph.WhatsAppClient, 'session', session)
        yield sent


@pytest.mark.integration
async def test_whatsapp_webhook_routes_retries_and_replies(bot, graph_requests):
    from langbot.pkg.pipeline.respback.respback import SendResponseBackStage

    ap = bot.ap
    app = Quart(__name__)
    await WebhookRouterGroup(ap, app).initialize()
    client = app.test_client()
    path = f'/bots/{BOT_UUID}'
    verification = await client.get(
        path, query_string={'hub.mode': 'subscribe', 'hub.verify_token': 'test-verify', 'hub.challenge': '42'}
    )
    assert verification.status_code == 200
    assert await verification.get_data() == b'42'

    sender = '16505551234'
    group = 'group-7'
    value = {
        'messaging_product': 'whatsapp',
        'metadata': {'phone_number_id': CONFIG['phone_number_id']},
        'messages': [
            {'id': 'wamid.a', 'from': sender, 'type': 'text', 'text': {'body': 'private'}},
            {'id': 'wamid.b', 'from': sender, 'group_id': group, 'type': 'text', 'text': {'body': 'shared'}},
        ],
    }
    payload = {
        'object': 'whatsapp_business_account',
        'entry': [{'id': CONFIG['waba_id'], 'changes': [{'field': 'messages', 'value': value}]}],
    }
    body = json.dumps(payload).encode()
    digest = hmac.new(CONFIG['app_secret'].encode(), body, hashlib.sha256).hexdigest()
    headers = {'Content-Type': 'application/json', 'X-Hub-Signature-256': f'sha256={digest}'}
    assert (await client.post(path, data=body + b' ', headers=headers)).status_code == 401
    assert not bot.adapter.background_tasks
    assert ap.query_pool.get_query_count(bot.execution_context) == 0

    # A retry must acknowledge both messages without creating any more queries.
    for _ in range(2):
        assert (await client.post(path, data=body, headers=headers)).status_code == 200
        await asyncio.wait_for(asyncio.gather(*bot.adapter.background_tasks), timeout=10)
        assert ap.query_pool.get_query_count(bot.execution_context) == 2, [log.text for log in bot.logger.logs]

    queries = sorted(ap.query_pool.queries, key=lambda query: query.pipeline_uuid)
    assert [(q.launcher_type.value, q.launcher_id, q.sender_id, q.pipeline_uuid) for q in queries] == [
        ('group', group, sender, 'group-chat'),
        ('person', sender, sender, 'person-chat'),
    ]

    # Supply the model's answer at the queue boundary and run the real delivery stage.
    stage = SendResponseBackStage(ap)
    for query in queries:
        query.resp_message_chain.append(text_chain(f'ack {query.message_chain}'))
        await stage.process(query, 'SendResponseBackStage')
        await ap.query_pool.remove_query(query)

    assert [auth for auth, _ in graph_requests] == ['Bearer test-access'] * 2
    assert [payload for _, payload in graph_requests] == [
        {
            'messaging_product': 'whatsapp',
            'type': 'text',
            'recipient_type': 'group',
            'to': group,
            'context': {'message_id': 'wamid.b'},
            'text': {'body': 'ack shared'},
        },
        {
            'messaging_product': 'whatsapp',
            'type': 'text',
            'recipient_type': 'individual',
            'to': sender,
            'text': {'body': 'ack private'},
        },
    ]
