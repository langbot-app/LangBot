"""Page-bot progress delegates to its workspace-scoped browser transport."""

from ...sources.web_page_bot_adapter import WebPageBotAdapter as PageBotTransport


class WebPageBotAdapter(PageBotTransport):
    async def reply_progress(self, message_source, message, quote_origin=False):
        if self._ws_adapter is None:
            return {'sent': False, 'reason': 'browser_not_connected'}
        return await self._ws_adapter.reply_progress(message_source, message, quote_origin)
