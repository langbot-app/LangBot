"""Prepare QWPad send operations before issuing any network writes."""

from langbot_plugin.api.entities.builtin.platform import message as msg
from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from .client import decimal_id

TEXT_LIMIT = 2000


def outgoing(chat: str, group: bool, message: msg.MessageChain, anchor: dict | None) -> list[tuple[str, dict]]:
    batches: list[list[dict]] = []
    current: list[dict] = []
    size = 0
    for component in message.root:
        if isinstance(component, msg.Source):
            continue
        if isinstance(component, msg.Plain):
            content = component.text
            subtype = 0
        elif group and isinstance(component, (msg.At, msg.AtAll)):
            content = '0' if isinstance(component, msg.AtAll) else decimal_id(component.target)
            if not content:
                raise ValueError('Invalid QWPad mention target')
            subtype = 1
        else:
            raise NotSupportedError(f'QWPad cannot send {component.type} in this conversation')
        while content:
            if size == TEXT_LIMIT or (subtype == 1 and len(content) > TEXT_LIMIT - size):
                batches.append(current)
                current = []
                size = 0
            take = len(content) if subtype == 1 else min(len(content), TEXT_LIMIT - size)
            current.append({'subtype': subtype, 'text': content[:take]})
            size += take
            content = content[take:]
    if current:
        batches.append(current)
    if not batches or not any(part['subtype'] or part['text'].strip() for batch in batches for part in batch):
        raise ValueError('Cannot send an empty QWPad message')
    request = []
    for batch in batches:
        if anchor:
            # The WeCom client needs two segments to render the reply body.
            request.append(
                ('/msg/sendHyperText', {'toId': chat, 'content': [{'subtype': 0, 'text': ''}, *batch], 'reply': anchor})
            )
            anchor = None
        elif any(part['subtype'] for part in batch):
            request.append(('/msg/sendHyperText', {'toId': chat, 'content': batch}))
        else:
            request.append(('/msg/sendText', {'toId': chat, 'content': ''.join(part['text'] for part in batch)}))
    return request
