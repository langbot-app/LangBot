"""Browser progress stays separate from reply content and history.

Reuse the frozen browser transport, placement checks and Core legacy-event bridge.
"""

from datetime import datetime

from langbot_plugin.api.entities.builtin.platform import events
from ...sources.websocket_adapter import WebSocketAdapter as WebSocketTransport
from ...sources.websocket_manager import ws_connection_manager


class WebSocketAdapter(WebSocketTransport):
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
