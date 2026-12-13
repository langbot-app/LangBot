"""Local-only EBA test entry point. Use isolated WebSocket queues with no external connection."""

import json
import runpy
from functools import wraps
from uuid import uuid4

from langbot_plugin.api.entities import events as plugin_events
from langbot_plugin.api.entities.builtin.platform import entities, events
from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
from langbot.pkg.api.http.service.agent import AgentService
from langbot.pkg.platform.sources.websocket_manager import ws_connection_manager


debug = AgentService.debug_agent
connections = {}


@wraps(debug)
async def capture(self, context, agent_uuid, payload, **kwargs):
    if payload.get('text') == 'TEST_OUTBOX':
        messages = []
        for name, conn in connections.items():
            while not conn.send_queue.empty():
                item = conn.send_queue.get_nowait()
                text = (item.get('data') or {}).get('content') or ''
                if text.startswith('AT-'):
                    messages.append([item.get('session_type'), name, text])
        return {'final_text': json.dumps(messages)}
    if payload.get('text') not in ('TEST_BOT_MESSAGE', 'TEST_BOT_CONFIRM'):
        return await debug(self, context, agent_uuid, payload, **kwargs)

    bot = await self.ap.platform_mgr.get_websocket_proxy_bot(context)

    if not connections:
        for name in ('original-chat', 'other-chat'):
            connections[name] = await ws_connection_manager.add_connection(
                websocket=None,
                scope=bot.adapter._scope(),
                pipeline_uuid='local-pipeline',
                session_type='group',
                session_id=name,
            )
    event = events.MessageReceivedEvent(
        message_id=str(uuid4()),
        sender=entities.User(id='websocket_original-chat'),
        chat_type=entities.ChatType.GROUP,
        chat_id='websocketgroup_original-chat',
        message_chain=MessageChain([Plain(text='Please delegate')]),
    )
    if payload['text'] == 'TEST_BOT_CONFIRM':
        # Exercise a real listener RPC, including its query-scoped get_bot_uuid.
        event.message_chain = MessageChain([Plain(text=payload['data']['reply'])])
        query, handled = await bot._begin_message(event, bot.adapter)
        try:
            assert not handled
            message = plugin_events.GroupNormalMessageReceived(
                launcher_type=query.launcher_type.value,
                launcher_id=query.launcher_id,
                sender_id=query.sender_id,
                query=query,
                message_event=query.message_event,
                message_chain=query.message_chain,
                text_message=str(query.message_chain),
            )
            result = await self.ap.plugin_connector.emit_event(message, ['huanghuoguoguo/AgentTeam'])
            assert result.is_prevented_default()
            return {'final_text': str(result.event.reply_message_chain)}
        finally:
            await self.ap.query_pool.remove_query(query)

    envelope = bot._eba_event_to_agent_envelope(event, bot.adapter)
    envelope.data.update(payload['data'])
    agent = await self.get_agent(context, agent_uuid)
    binding = bot._agent_product_to_binding(agent, {'id': 'test-route'}, event.type, bot.bot_entity.uuid)
    text = ''
    async for part in self.ap.agent_run_orchestrator.run(
        envelope,
        binding,
        adapter_context={
            '_execution_context': bot.execution_context,
            '_delivery_adapter': bot.adapter,
            '_platform_event': event,
        },
    ):
        text = self._provider_output_to_text(part) or text
    return {'final_text': text}


AgentService.debug_agent = capture
runpy.run_module('langbot', run_name='__main__')
