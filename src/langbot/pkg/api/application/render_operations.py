import asyncio
import json
import uuid
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import Field
from typing_extensions import TypedDict

from ...persistence.workspace_metadata import upsert_workspace_metadata
from ...render.client import RenderError, request
from ...render import service
from ...render.templates import default_templates
from ...utils.outbound_url import assert_safe_outbound_url
from ..authz import Permission
from ..context import PrincipalType
from ..secrets import SECRET_MASK
from .contracts import Input, Operation
from ...utils.workspace_cipher import cipher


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


def view(config):
    return {'services': {'render': {**config, 'token': SECRET_MASK if config['token'] else ''}}}


async def get_settings(ap, context, payload):
    return view(await service.stored(ap, context.workspace_uuid))


async def update_settings(ap, context, payload):
    workspace = context.workspace_uuid
    incoming = payload.services.render
    config = await service.stored(ap, workspace)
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
    if incoming.provider == 'space' and not await service.account_key(ap, context):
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


class TemplatesView(TypedDict):
    card: str
    html: str


async def get_templates(ap, context, payload):
    return default_templates()


async def test_connection(ap, context, payload):
    endpoint, _ = await service.connection(ap, context)
    await request(endpoint, '<p>OK</p>', 64, 'png', probe=True)
    return {'ok': True}


async def render(ap, context, payload):
    html = isinstance(payload, Html)
    if html and not (payload.html or payload.template):
        raise ValueError('Supply html or template')
    fmt = payload.format if html else 'png'
    pages = await service.pictures(ap, context, payload.html if html else payload.text, payload, html=html)
    return await store_pages(ap, context, pages, fmt)


async def store_pages(ap, context, pages, fmt):
    output = []
    for data, width, height in pages:
        key = await ap.storage_mgr.save_scoped(
            context, owner_type='upload_image', owner='render', key=f'{uuid.uuid4()}.{fmt}', value=data
        )
        output.append({'image': key, 'width': width, 'height': height})
    return {**output[0], 'images': output}


class ConversionResult(Result):
    text: str
    reason: str
    code: str


async def convert(ap, context, payload):
    args = payload.model_dump(exclude={'mode', 'input'})
    card = Html(html=payload.input, **args) if payload.mode == 'html' else Text(text=payload.input, **args)
    pages, reason = await service.message_pages(ap, context, payload.input, card, html=payload.mode == 'html')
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
        Operation(
            'services.render.templates',
            Permission.WORKSPACE_VIEW,
            get_templates,
            Input,
            TemplatesView,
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
            authorization_order='permission_first',
        ),
    ]
