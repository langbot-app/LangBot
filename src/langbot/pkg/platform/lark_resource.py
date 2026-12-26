"""Streamed access to Lark/Feishu message resources.

Videos and large files are not downloaded when a message arrives. The message
component carries an opaque resource ID; the bytes are streamed when a Runner
reads the attachment, and only then.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import typing

import httpx
import lark_oapi
from lark_oapi.core.token.manager import TokenManager

import langbot_plugin.api.entities.builtin.platform.message as platform_message

from ..entity.errors.platform import SafeAttachmentError

# Files up to this size are still inlined, so existing plugins keep their bytes.
MAX_INLINE_FILE_BYTES = 10 * 1024 * 1024
_CHUNK_BYTES = 256 * 1024
_PREFIX = 'lark-resource'
_ID_PART = re.compile(r'^[A-Za-z0-9_\-]+$')


class LarkResourceError(SafeAttachmentError):
    """A resource cannot be downloaded; the message never contains credentials."""


@dataclasses.dataclass(frozen=True)
class LarkResource:
    message_id: str
    file_key: str
    tenant_key: str | None = None

    def encode(self) -> str:
        parts = [_PREFIX, self.message_id, self.file_key]
        if self.tenant_key:
            parts.append(self.tenant_key)
        return ':'.join(parts)

    @property
    def valid(self) -> bool:
        # A key containing a separator must not be read back as another field.
        return LarkResource.decode(self.encode()) == self

    @classmethod
    def decode(cls, value: typing.Any) -> LarkResource | None:
        parts = str(value or '').split(':')
        if len(parts) not in (3, 4) or parts[0] != _PREFIX or not all(_ID_PART.match(p) for p in parts[1:]):
            return None
        return cls(*parts[1:])


def deferred_file(message_id: str, file_key: str, name: str, *, default_name: str) -> platform_message.MessageComponent:
    """Describe a file whose bytes are streamed on demand."""
    resource = LarkResource(str(message_id or ''), str(file_key or ''))
    if not resource.valid:
        return platform_message.Plain(text=f'[File {name or default_name}: not available]')
    return platform_message.File(id=resource.encode(), name=name or default_name)


def bind_tenant(chain: typing.Iterable[platform_message.MessageComponent], tenant_key: str | None) -> None:
    """Record the tenant a store (ISV) app must use to read these files."""
    if not tenant_key:
        return
    for component in chain:
        if isinstance(component, platform_message.File):
            resource = LarkResource.decode(component.id)
            if resource is not None:
                component.id = dataclasses.replace(resource, tenant_key=str(tenant_key)).encode()
        elif isinstance(component, platform_message.Quote):
            bind_tenant(component.origin, tenant_key)


async def stream_resource(
    api_client: lark_oapi.Client,
    resource: LarkResource,
    *,
    tenant_token: str | None = None,
) -> typing.AsyncGenerator[bytes, None]:
    """Yield the bytes of one message resource without buffering the whole file."""
    config = api_client._config
    if tenant_token is None:
        if config.app_type == lark_oapi.AppType.ISV:
            raise LarkResourceError('tenant access token is unavailable')
        tenant_token = await asyncio.to_thread(TokenManager.get_self_tenant_token, config)
    url = f'{config.domain}/open-apis/im/v1/messages/{resource.message_id}/resources/{resource.file_key}'
    timeout = httpx.Timeout(30.0, read=60.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream(
            'GET', url, params={'type': 'file'}, headers={'Authorization': f'Bearer {tenant_token}'}
        ) as response:
            if response.status_code != 200:
                raise LarkResourceError(f'HTTP {response.status_code}{await _error_detail(response)}')
            if 'content-disposition' not in response.headers and response.headers.get('content-type', '').startswith(
                'application/json'
            ):
                raise LarkResourceError(f'unexpected response{await _error_detail(response)}')
            async for chunk in response.aiter_bytes(_CHUNK_BYTES):
                yield chunk


async def _error_detail(response: httpx.Response) -> str:
    body = b''
    async for chunk in response.aiter_bytes(4096):
        body += chunk
        if len(body) >= 4096:
            break
    try:
        payload = json.loads(body)
        return f' (code {int(payload["code"])})'
    except (ValueError, KeyError, TypeError):
        return ''


async def read_inline_file(api_client: lark_oapi.Client, message_id: str, file_key: str) -> bytes | None:
    """Read a small file, or None when it is too large or must be deferred."""
    resource = LarkResource(str(message_id or ''), str(file_key or ''))
    if not resource.valid:
        return None
    body = bytearray()
    stream = stream_resource(api_client, resource)
    try:
        async for chunk in stream:
            body.extend(chunk)
            if len(body) > MAX_INLINE_FILE_BYTES:
                return None
    except Exception:
        # Reading the attachment later reports the concrete failure.
        return None
    finally:
        await stream.aclose()
    return bytes(body)
