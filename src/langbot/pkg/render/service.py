import asyncio
import json
import os
from pathlib import Path
from dataclasses import dataclass, field
from io import BytesIO
from PIL import Image

from ..cloud.model_catalog import models_gateway
from ..persistence.workspace_metadata import get_workspace_metadata
from ..utils.workspace_cipher import cipher
from .client import RenderError, request, select_endpoint, space_endpoint
from .templates import render_template
from .text_image import TextImageRenderer


@dataclass
class Card:
    width: int = 800
    template: str = ''
    data: dict = field(default_factory=dict)
    format: str = 'png'


async def account_key(ap, context):
    if ap.instance_config.data.get('space', {}).get('disable_models_service'):
        return ''
    gateway = await models_gateway(ap, context.workspace_uuid)
    return gateway[1] if gateway else ''


async def stored(ap, workspace):
    record = await get_workspace_metadata(ap.persistence_mgr, workspace, 'services.render')
    return json.loads(record) if record else {'provider': None, 'url': '', 'token': ''}


async def connection(ap, context):
    settings = await stored(ap, context.workspace_uuid)
    if settings['provider'] == 'custom' and settings['token']:
        settings['token'] = (
            cipher(ap, context.workspace_uuid, b'services.render').decrypt(settings['token'].encode()).decode()
        )
    key = await account_key(ap, context) if settings['provider'] in (None, 'space') else ''
    endpoint = select_endpoint(ap, settings, key)
    alternate = space_endpoint(ap, key) if key and settings['provider'] is None and not endpoint.space else None
    return endpoint, alternate


def font_candidates(configured):
    if configured:
        yield configured
    yield str(Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts' / 'msyh.ttc')
    yield '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'
    yield '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc'
    yield '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc'


def pil(ap, text, width, font_path):
    renderer = TextImageRenderer(ap)
    required = {char for char in text if not char.isascii() and not char.isspace()}
    for candidate in font_candidates(font_path):
        try:
            font = renderer.get_font(candidate)
        except OSError:
            continue
        missing = bytes(font.getmask('\U0010ffff'))
        if not any(bytes(font.getmask(char)) == missing for char in required):
            break
    else:
        raise RenderError(message='No suitable font for the message text.')
    stream = BytesIO()
    renderer.text_to_image(text, stream, width, font_path=candidate)
    with Image.open(stream) as image:
        return stream.getvalue(), image.width, image.height


async def pictures(
    ap, context, content, payload, *, html=False, message=False, font_path='', bot_name='', sender_name=''
):
    fmt = payload.format if html else 'png'

    def document(part):
        return render_template(
            part, html=html, template=payload.template, data=payload.data, bot_name=bot_name, sender_name=sender_name
        )

    try:
        endpoint, alternate = await connection(ap, context)

        async def page(part, dsf):
            nonlocal endpoint
            try:
                return await request(endpoint, document(part), payload.width, fmt, dsf=dsf)
            except RenderError as exc:
                if exc.code == 'render_connection_failed' and alternate and endpoint != alternate:
                    endpoint = alternate
                    return await request(endpoint, document(part), payload.width, fmt, dsf=dsf)
                raise

        async def pages(part, dsf, depth):
            try:
                return [await page(part, dsf)]
            except RenderError as exc:
                if exc.status != 413:
                    raise
                if dsf > 1:
                    return await pages(part, 1, depth)
                if html or depth >= 6 or len(part) < 2:
                    raise
                middle = len(part) // 2
                newline = part.rfind('\n', middle // 2, middle)
                cut = newline + 1 if newline >= 0 else middle
                return await pages(part[:cut], 1, depth + 1) + await pages(part[cut:], 1, depth + 1)

        return await pages(content, 2, 0)
    except RenderError:
        if html or message:
            raise
        return [await asyncio.to_thread(pil, ap, content, payload.width, font_path)]


async def message_pages(ap, context, content, payload, *, html=False, **kwargs):
    reason = ''
    try:
        pages = await pictures(ap, context, content, payload, html=html, message=True, **kwargs)
    except Exception as exc:
        if isinstance(exc, RenderError) and exc.code == 'too_large':
            reason = str(exc)
            ap.logger.warning('Message conversion too_large: %s', reason)
        if html and reason:
            return [], reason
        try:
            pages = [await asyncio.to_thread(pil, ap, content, payload.width, kwargs.get('font_path', ''))]
        except Exception:
            pages = []
    return pages, reason
