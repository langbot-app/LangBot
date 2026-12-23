"""Page-bot progress delegates to its workspace-scoped browser transport."""

from langbot_plugin.api.entities.builtin.platform import events

from ...sources.web_page_bot_adapter import WebPageBotAdapter as PageBotTransport


class WebPageBotAdapter(PageBotTransport):
    _owner_uuid: str = ''
    _inbound_id: str = ''
    _monitoring_id: str | None = None

    async def on_monitoring_message_created(self, query, monitoring_message_id):
        self._monitoring_id = monitoring_message_id

    async def _link_answer(self, source, reply):
        # Only the retained server-side history carries the monitoring reference.
        if not reply or not reply.get('is_final'):
            return reply
        pipeline, session = await self._ws_adapter._get_message_context(source)
        kind = 'group' if isinstance(source, events.GroupMessage) else 'person'
        item = self._ws_adapter.feedback_target(pipeline, kind, session, reply['id'])
        if item is not None:
            object.__setattr__(item, '_feedback_link', (self._owner_uuid, self._monitoring_id, self._inbound_id))
        return reply

    async def reply_message(self, message_source, message, quote_origin=False):
        reply = await super().reply_message(message_source, message, quote_origin)
        return await self._link_answer(message_source, reply)

    async def reply_message_chunk(self, message_source, bot_message, message, quote_origin=False, is_final=False):
        reply = await super().reply_message_chunk(message_source, bot_message, message, quote_origin, is_final)
        return await self._link_answer(message_source, reply)

    async def reply_progress(self, message_source, message, quote_origin=False):
        if self._ws_adapter is None:
            return {'sent': False, 'reason': 'browser_not_connected'}
        return await self._ws_adapter.reply_progress(message_source, message, quote_origin)
