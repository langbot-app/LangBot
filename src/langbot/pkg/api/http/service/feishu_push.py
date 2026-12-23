import base64
import hmac
import re
import time
import binascii


class PushError(ValueError):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def check_signature(body: dict, secret: str) -> None:
    timestamp = str(body.get('timestamp', ''))
    sign = body.get('sign')
    if re.fullmatch(r'[0-9]{1,12}', timestamp) and abs(int(time.time()) - int(timestamp)) <= 3600:
        digest = hmac.digest(f'{timestamp}\n{secret}'.encode(), b'', 'sha256')
        if isinstance(sign, str) and hmac.compare_digest(base64.b64encode(digest), sign.encode()):
            return
    raise PushError(19021, 'Invalid signature or expired timestamp')


def _card_text(node):
    if isinstance(node, list):
        return '\n'.join(filter(None, map(_card_text, node)))
    if not isinstance(node, dict):
        return ''
    tag = node.get('tag')
    if tag in ('plain_text', 'lark_md', 'markdown'):
        value = node.get('content', '')
        return value if isinstance(value, str) else ''
    if tag == 'button':
        label = _card_text(node.get('text'))
        url = node.get('url') or (node.get('multi_url') or {}).get('url')
        return f'{label}: {url}' if url else label
    return '\n'.join(
        filter(None, (_card_text(node.get(key)) for key in ('text', 'fields', 'elements', 'columns', 'actions')))
    )


def _post_text(post, warnings):
    language = post.get('zh_cn') or post.get('en_us') or next(iter(post.values()), {})
    lines = [language.get('title', '')]
    for line in language['content']:
        parts = []
        for item in line:
            match item['tag']:
                case 'text':
                    parts.append(item['text'])
                case 'a':
                    parts.append(f'{item["text"]}({item["href"]})')
                case 'at':
                    parts.append('@' + (item.get('user_name') or item['user_id']))
                case 'emotion':
                    parts.append(f':{item["emoji_type"]}:')
                case 'img':
                    warnings['warning'] = 'Skipped Feishu image_key'
        lines.append(''.join(parts))
    return '\n'.join(filter(None, lines))


_MENTION = re.compile(r"""<at\s+user_id=["']([^"']+)["']\s*>(.*?)</at>""", re.DOTALL)


def _text_chain(text):
    chain = []
    start = 0
    for mention in _MENTION.finditer(text):
        if start < mention.start():
            chain.append({'type': 'Plain', 'text': text[start : mention.start()]})
        user_id, name = mention.groups()
        chain.append({'type': 'AtAll'} if user_id == 'all' else {'type': 'Plain', 'text': '@' + (name or user_id)})
        start = mention.end()
    if start < len(text):
        chain.append({'type': 'Plain', 'text': text[start:]})
    return chain


def convert_feishu_message(body: dict) -> tuple[list[dict], dict]:
    warnings = {}
    try:
        content = body.get('content', {})
        match body.get('msg_type'):
            case 'langbot':
                return _native_chain(content['message_chain']), warnings
            case 'text':
                text = content['text']
                if isinstance(text, str) and text.strip():
                    return _text_chain(text), warnings
            case 'post':
                text = _post_text(content['post'], warnings)
            case 'interactive':
                card = body.get('card') or content['card']
                title = _card_text(card.get('header', {}).get('title'))
                elements = _card_text(card.get('body', card).get('elements'))
                text = '\n'.join(filter(None, (title, elements)))
            case 'image':
                raise PushError(9499, 'Feishu image_key cannot be resolved outside Feishu')
            case _:
                raise PushError(9499, 'Unsupported msg_type')
        if isinstance(text, str) and text.strip():
            return [{'type': 'Plain', 'text': text}], warnings
    except (AttributeError, KeyError, TypeError, RecursionError):
        pass
    raise PushError(9499, 'Missing or invalid message content')


def _native_chain(items):
    if not isinstance(items, list) or not items:
        raise PushError(9499, 'Expected a non-empty message_chain')
    result = []
    for item in items:
        kind = item.get('type') if isinstance(item, dict) else None
        if kind == 'Plain' and isinstance(item.get('text'), str) and item['text'].strip():
            result.append({'type': kind, 'text': item['text']})
        elif kind == 'AtAll':
            result.append({'type': kind})
        elif kind == 'Image' and set(item) == {'type', 'base64'} and isinstance(item['base64'], str):
            encoded = item['base64']
            prefix = re.match(r'^data:image/[a-zA-Z0-9.+-]+;base64,', encoded)
            raw = encoded[prefix.end() :] if prefix else encoded
            try:
                if not base64.b64decode(raw, validate=True):
                    raise ValueError
            except (ValueError, binascii.Error):
                raise PushError(9499, 'Invalid Image base64') from None
            result.append({'type': kind, 'base64': encoded if prefix else 'data:image/jpeg;base64,' + raw})
        else:
            raise PushError(9499, f'Invalid or unsupported message_chain component: {kind}')
    return result
