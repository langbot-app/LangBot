"""Keep what a Chat answers when a workflow step calls it."""


class ChatAnswers:
    """The bot's adapter, noting every answer; it sends them only when asked to."""

    def __init__(self, adapter, deliver):
        self._adapter = adapter
        self._deliver = deliver
        self.chains = []
        self._streamed = {}

    @property
    def __class__(self):
        # Reports and adapter checks see the platform, not this wrapper.
        return type(self._adapter)

    def __getattr__(self, name):
        return getattr(self._adapter, name)

    async def is_stream_output_supported(self):
        return self._deliver and await self._adapter.is_stream_output_supported()

    async def reply_message(self, message_source, message, quote_origin=False):
        self.chains.append(message)
        if self._deliver:
            return await self._adapter.reply_message(message_source, message, quote_origin)

    async def reply_message_chunk(self, message_source, bot_message, message, quote_origin=False, is_final=False):
        # Chunks repeat the text so far; the last one is the answer.
        if is_final:
            self.chains.append(message)
        return await self._adapter.reply_message_chunk(message_source, bot_message, message, quote_origin, is_final)
