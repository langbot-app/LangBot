"""Browser progress stays separate from reply content and history.

Reuse the frozen browser transport, placement checks and Core legacy-event bridge.
"""

from datetime import datetime
import uuid

from langbot_plugin.api.entities.builtin.platform import events
from ...sources.websocket_adapter import WebSocketAdapter as WebSocketTransport
from ...sources.websocket_manager import ws_connection_manager


class WebSocketAdapter(WebSocketTransport):
    async def handle_websocket_message(self, connection, message_data, owner_bot=None):
        # The transport writes stream_enabled before scheduling the listener.
        # Give each turn its own setting while sharing history, queues and task limits.
        target = owner_bot.adapter if owner_bot else self
        listeners = target.listeners or self.listeners
        kind = events.GroupMessage if connection.session_type == 'group' else events.FriendMessage
        listener = listeners.get(kind)

        async def dispatch(event, transport):
            # History numbers restart in every dialog. Monitoring keys must not.
            event.message_chain.source.id = uuid.uuid4().hex
            adapter = transport
            if owner_bot:
                adapter = target.model_copy()
                adapter.set_ws_adapter(transport)
                adapter._owner_uuid = owner_bot.bot_entity.uuid
                adapter._inbound_id = event.message_chain.message_id
            await listener(event, adapter)

        if owner_bot:
            target.set_ws_adapter(self)
        turn = self.model_copy(update={'listeners': {kind: dispatch} if listener else {}})
        await WebSocketTransport.handle_websocket_message(turn, connection, message_data)

    def feedback_target(self, pipeline_uuid, session_type, session_id, message_id):
        session = self.websocket_group_session if session_type == 'group' else self.websocket_person_session
        key = self._conversation_key(pipeline_uuid, session_id)
        for item in reversed(session.message_lists.get(key, ())):
            if item.role == 'assistant' and str(item.id) == str(message_id):
                return item
        return None

    async def reply_progress(self, message_source, message, quote_origin=False):
        pipeline_uuid, session_id = await self._get_message_context(message_source)
        session_type = 'group' if isinstance(message_source, events.GroupMessage) else 'person'
        payload = {
            'type': 'activity',
            'session_type': session_type,
            'data': {
                'content': str(message)[:2000],
                'timestamp': datetime.now().isoformat(),
                'is_final': False,
            },
        }
        connections = await ws_connection_manager.get_connections_by_pipeline(pipeline_uuid, scope=self._scope())
        for connection in connections:
            if (
                connection.is_active
                and connection.session_type == session_type
                and connection.session_id == session_id
                and not connection.send_queue.full()
            ):
                # No await between capacity check and enqueue: optional progress must
                # never evict an answer from a slow browser's queue.
                connection.send_queue.put_nowait(payload)
        return payload
