"""Workspace-owned search provider settings."""

import base64
import json
from typing import Literal
from typing_extensions import TypedDict

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ...persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata
from ...i18n import t
from ..secrets import SECRET_MASK
from .contracts import ApplicationAPIError, ApplicationAPIException, Input


class SearchSettings(Input):
    provider: Literal['space', 'deepseek']
    api_key: str | None = None


class Services(Input):
    search: SearchSettings


class Settings(Input):
    services: Services


class SearchView(TypedDict):
    provider: Literal['space', 'deepseek']
    api_key: str


class ServicesView(TypedDict):
    search: SearchView


class SettingsView(TypedDict):
    services: ServicesView


def cipher(ap, workspace, purpose=b'services.search'):
    secret = ap.instance_config.data['system']['jwt']['secret'].encode()
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=workspace.encode(), info=purpose).derive(secret)
    return Fernet(base64.urlsafe_b64encode(key))


async def stored(ap, workspace):
    raw = await get_workspace_metadata(ap.persistence_mgr, workspace, 'services.search')
    return json.loads(raw) if raw else {'provider': 'space', 'api_key': ''}


def masked(settings):
    return {'services': {'search': {**settings, 'api_key': SECRET_MASK if settings['api_key'] else ''}}}


async def get_settings(ap, context, payload):
    return masked(await stored(ap, context.workspace_uuid))


async def update_settings(ap, context, payload):
    workspace = context.workspace_uuid
    submitted = payload.services.search
    settings = await stored(ap, workspace)
    if submitted.api_key not in (None, SECRET_MASK):
        key = submitted.api_key.strip()
        settings['api_key'] = cipher(ap, workspace).encrypt(key.encode()).decode() if key else ''
    if submitted.provider == 'deepseek' and not settings['api_key']:
        raise ApplicationAPIException(
            ApplicationAPIError('web_search_invalid_key', t('DeepSeek API key is required'), 400)
        )
    settings['provider'] = submitted.provider
    await upsert_workspace_metadata(ap.persistence_mgr, workspace, 'services.search', json.dumps(settings))
    return masked(settings)
