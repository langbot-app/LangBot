import asyncio
import json
import uuid
from io import BytesIO
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import Field
from PIL import Image
from typing_extensions import TypedDict

from ...persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata
from ...render.client import RenderError, request, select_endpoint, space_endpoint
from ...render.templates import render_template
from ...utils.outbound_url import assert_safe_outbound_url
from ..authz import Permission
from ..context import PrincipalType
from ..secrets import SECRET_MASK
from .contracts import ApplicationAPIException, Input, Operation
from .search_settings import cipher
from .web_operations import _gateway


class Provider(Input):
    provider: Literal['custom', 'space', 'off'] | None
    url: str = ''
    token: str | None = None


class Services(Input):
    render: Provider


class Settings(Input):
    services: Services


class ProviderView(TypedDict):
    provider: Literal['custom', 'space', 'off'] | None
    url: str
    token: str


class ServicesView(TypedDict):
    render: ProviderView


class SettingsView(TypedDict):
    services: ServicesView


class Common(Input):
    width: int = Field(default=800, ge=1, le=2000)
    template: str = ''
    data: dict[str, Any] = Field(default_factory=dict)


class Text(Common):
    text: str = Field(min_length=1)


class Html(Common):
    html: str = ''
    format: Literal['png', 'jpeg'] = 'png'


class Picture(TypedDict):
    image: str
    width: int
    height: int


class Conversion(Common):
    mode: Literal['html', 'text_image']
    input: str


class Result(Picture):
    images: list[Picture]


async def stored(ap, workspace):
    record = await get_workspace_metadata(ap.persistence_mgr, workspace, 'services.render')
    return json.loads(record) if record else {'provider': None, 'url': '', 'token': ''}


def view(config):
    return {'services': {'render': {**config, 'token': SECRET_MASK if config['token'] else ''}}}


async def get_settings(ap, context, payload):
    return view(await stored(ap, context.workspace_uuid))


async def account_key(ap, context):
    try:
        return (await _gateway(ap, context))[1]
    except ApplicationAPIException:
        return ''


async def update_settings(ap, context, payload):
    workspace = context.workspace_uuid
    incoming = payload.services.render
    config = await stored(ap, workspace)
    url = incoming.url.strip().rstrip('/')
    if incoming.provider == 'custom':
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ('http', 'https')
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError('Invalid renderer base URL')
        if ap.deployment.mode == 'cloud':
            await asyncio.to_thread(assert_safe_outbound_url, url)
    if incoming.provider == 'space' and not await account_key(ap, context):
        raise RenderError('render_needs_account', 409)
    if config['url'] != url:
        config['token'] = ''
    if incoming.token not in (None, SECRET_MASK):
        config['token'] = (
            cipher(ap, workspace, b'services.render').encrypt(incoming.token.encode()).decode()
            if incoming.token
            else ''
        )
    config.update(provider=incoming.provider, url=url)
    await upsert_workspace_metadata(ap.persistence_mgr, workspace, 'services.render', json.dumps(config))
    return view(config)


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


async def test_connection(ap, context, payload):
    endpoint, _ = await connection(ap, context)
    await request(endpoint, '<p>OK</p>', 64, 'png', probe=True)
    return {'ok': True}


def pil(ap, text, width, font_path):
    from ...pipeline.longtext.strategies.image import Text2ImageStrategy

    stream = BytesIO()
    Text2ImageStrategy(ap).text_to_image(text, stream, width, font_path=font_path or 'DejaVuSans.ttf')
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
                if (html and not message) or depth >= 6 or len(part) < 2:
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


async def render(ap, context, payload):
    html = isinstance(payload, Html)
    if html and not (payload.html or payload.template):
        raise ValueError('Supply html or template')
    fmt = payload.format if html else 'png'
    pages = await pictures(ap, context, payload.html if html else payload.text, payload, html=html)
    return await store_pages(ap, context, pages, fmt)


async def store_pages(ap, context, pages, fmt):
    output = []
    for data, width, height in pages:
        key = await ap.storage_mgr.save_scoped(
            context, owner_type='upload_image', owner='render', key=f'{uuid.uuid4()}.{fmt}', value=data
        )
        output.append({'image': key, 'width': width, 'height': height})
    return {**output[0], 'images': output}


async def message_pages(ap, context, content, payload, **kwargs):
    reason = ''
    try:
        pages = await pictures(ap, context, content, payload, html=isinstance(payload, Html), message=True, **kwargs)
    except Exception as exc:
        if isinstance(exc, RenderError) and exc.code == 'too_large':
            reason = str(exc)
            ap.logger.warning('Message conversion too_large after scale reduction and text reflow: %s', reason)
        try:
            pages = [await asyncio.to_thread(pil, ap, content, payload.width, kwargs.get('font_path', ''))]
        except Exception:
            pages = []
    return pages, reason


class ConversionResult(Result):
    text: str
    reason: str
    code: str


async def convert(ap, context, payload):
    args = payload.model_dump(exclude={'mode', 'input'})
    card = Html(html=payload.input, **args) if payload.mode == 'html' else Text(text=payload.input, **args)
    pages, reason = await message_pages(ap, context, payload.input, card)
    result = (
        await store_pages(ap, context, pages, 'png') if pages else {'image': '', 'width': 0, 'height': 0, 'images': []}
    )
    return {**result, 'text': '' if pages else payload.input, 'reason': reason, 'code': 'too_large' if reason else ''}


def operations():
    accounts = frozenset({PrincipalType.ACCOUNT})
    return [
        Operation('services.render.get', Permission.WORKSPACE_VIEW, get_settings, Input, SettingsView),
        Operation(
            'services.render.update',
            Permission.WORKSPACE_UPDATE,
            update_settings,
            Settings,
            SettingsView,
            True,
            principals=accounts,
        ),
        Operation(
            'services.render.test',
            Permission.WORKSPACE_UPDATE,
            test_connection,
            Input,
            dict[str, bool],
            True,
            principals=accounts,
        ),
        Operation('render.text', Permission.RUNTIME_OPERATE, render, Text, Result, True),
        Operation('render.html', Permission.RUNTIME_OPERATE, render, Html, Result, True),
        Operation(
            'render.convert',
            Permission.RUNTIME_OPERATE,
            convert,
            Conversion,
            ConversionResult,
            True,
            principals=frozenset({PrincipalType.PROCESSOR}),
        ),
    ]
