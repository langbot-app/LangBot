"""Explicit GWPad actions for media without a standard LangBot component."""

import base64
from html import escape

from langbot_plugin.api.entities.builtin.platform.errors import NotSupportedError

from .directory import identifier


def _encoded(value: str) -> str:
    if not isinstance(value, str) or not value or not base64.b64decode(value, validate=True):
        raise ValueError('GWPad requires non-empty Base64 media')
    return value


def _gif(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError('GWPad requires Base64 GIF data')
    data = base64.b64decode(value, validate=True)
    if len(data) < 14 or not data.startswith((b'GIF87a', b'GIF89a')):
        raise ValueError('GWPad requires a GIF87a or GIF89a image')
    return value


def _coordinate(value: float, limit: int) -> float:
    if type(value) not in (float, int) or not -limit <= value <= limit:
        raise ValueError('Invalid GWPad coordinate')
    return value


def _label(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError('Invalid GWPad location label')
    # The gateway interpolates both fields into XML attributes.
    return escape(value.strip(), quote=True)


def action_payload(action: str, params: dict) -> tuple[str, dict]:
    if action not in ('send_video', 'send_location', 'send_gif'):
        raise NotSupportedError('Unknown GWPad action')
    if not isinstance(params, dict) or not isinstance(params.get('target_id'), str):
        raise ValueError('GWPad requires a target ID')
    chat = params['target_id'].strip()
    chat = identifier(chat, group=chat.endswith('@chatroom'))
    if action == 'send_gif':
        if params.keys() - {'target_id', 'gif_base64'}:
            raise ValueError('Unexpected GWPad GIF parameters')
        return '/Msg/SendEmoji', {'ToWxid': chat, 'EmojiBase64': _gif(params.get('gif_base64'))}
    if action == 'send_video':
        duration = params.get('duration_seconds')
        if params.keys() - {'target_id', 'video_base64', 'thumbnail_base64', 'duration_seconds'}:
            raise ValueError('Unexpected GWPad video parameters')
        if type(duration) is not int or not 0 < duration <= 0xFFFFFFFF:
            raise ValueError('GWPad video duration must be a positive integer in seconds')
        return '/Msg/SendVideo', {
            'ToWxid': chat,
            'Base64': _encoded(params.get('video_base64')),
            'ImageBase64': _encoded(params.get('thumbnail_base64')),
            'PlayLength': duration,
        }
    if params.keys() - {'target_id', 'latitude', 'longitude', 'label', 'name', 'scale'}:
        raise ValueError('Unexpected GWPad location parameters')
    scale = params.get('scale', 16)
    if type(scale) is not int or scale <= 0:
        raise ValueError('GWPad map scale must be a positive integer')
    return '/Msg/ShareLocation', {
        'ToWxid': chat,
        'X': _coordinate(params.get('latitude'), 90),
        'Y': _coordinate(params.get('longitude'), 180),
        'Label': _label(params.get('label')),
        'Poiname': _label(params.get('name', params.get('label'))),
        'Scale': scale,
    }
