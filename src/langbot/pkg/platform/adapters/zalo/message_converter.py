from datetime import datetime
import re
from urllib.parse import urlsplit

from langbot_plugin.api.definition.abstract.platform.adapter import AbstractMessageConverter
from langbot_plugin.api.entities.builtin.platform import message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from .types import TEXT_LIMIT


def _image_url(value: str | None) -> bool:
    url = urlsplit(value or '')
    return url.scheme in ('http', 'https') and bool(url.hostname) and url.username is None


class ZaloMessageConverter(AbstractMessageConverter):
    @staticmethod
    async def target2yiri(message: dict, sent: datetime, bot_id: str, bot_name: str) -> msg.MessageChain:
        parts = [msg.Source(id=str(message['message_id']), time=sent)]
        photo = message.get('photo_url')
        if photo and _image_url(photo):
            parts.append(msg.Image(url=photo))
        text = message.get('text') or message.get('caption') or ''
        # The Bot API supplies plain text, without structured mention offsets.
        if message['chat']['chat_type'] == 'GROUP' and bot_name:
            pattern = rf'(?<!\S)@{re.escape(bot_name)}(?=\s|$|[,:!?])'
            start = 0
            for match in re.finditer(pattern, text, re.IGNORECASE):
                if match.start() > start:
                    parts.append(msg.Plain(text=text[start : match.start()]))
                parts.append(msg.At(target=bot_id, display=bot_name))
                start = match.end()
            text = text[start:]
        if text:
            parts.append(msg.Plain(text=text))
        if len(parts) == 1:
            parts.append(msg.Unknown(text=message.get('message_type') or 'unsupported'))
        return msg.MessageChain(parts)

    @staticmethod
    async def yiri2target(chain: msg.MessageChain) -> list[tuple[str, dict]]:
        calls = []
        text = []

        def flush():
            body = ''.join(text)
            for start in range(0, len(body), TEXT_LIMIT):
                calls.append(('sendMessage', {'text': body[start : start + TEXT_LIMIT]}))
            text.clear()

        for part in chain:
            if isinstance(part, msg.Source):
                continue
            if isinstance(part, msg.Plain):
                text.append(part.text)
            elif isinstance(part, msg.At):
                text.append(str(part))
            elif isinstance(part, msg.Image) and _image_url(part.url):
                flush()
                calls.append(('sendPhoto', {'photo': part.url}))
            else:
                raise NotSupportedError(f'send_message:{part.type}')
        flush()
        if not calls:
            raise ValueError('Empty Zalo message')
        return calls
