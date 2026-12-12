"""Async Meta Graph API client for the WhatsApp Business Cloud API.

Only the endpoints the adapter needs are wrapped. Response bodies are read
through the shared bounded helpers in ``langbot.pkg.utils.httpclient`` so an
oversized or hostile reply cannot exhaust process memory, and no secret or
signed media URL is ever written to a log line.
"""

from __future__ import annotations

import asyncio
import json
import typing

import aiohttp

from langbot.pkg.utils import httpclient

from .types import DEFAULT_GRAPH_API_VERSION, GRAPH_API_BASE_URL

DEFAULT_TIMEOUT_SECONDS = 30.0
MEDIA_TIMEOUT_SECONDS = 120.0
MAX_JSON_RESPONSE_BYTES = 4 * 1024 * 1024


class WhatsAppAPIError(Exception):
    """A Graph API failure that carries Meta's machine-readable error code."""

    def __init__(self, code: typing.Any, title: str, message: str, *, status: int = 0, details: str = ''):
        super().__init__(f'WhatsApp API error {code} ({title}): {message}')
        self.code = int(code or 0)
        self.title = title
        self.message = message
        self.status = int(status or 0)
        self.details = details


def error_from_body(body: typing.Any, status: int) -> WhatsAppAPIError:
    """Build an error from a Graph API body, tolerating non-JSON responses."""
    error = body.get('error') if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return WhatsAppAPIError(0, 'http_error', f'Graph API returned HTTP {status}', status=status)
    error_data = error.get('error_data')
    details = str(error_data.get('details') or '') if isinstance(error_data, dict) else ''
    return WhatsAppAPIError(
        error.get('code') or 0,
        str(error.get('type') or error.get('title') or 'graph_error'),
        str(error.get('message') or ''),
        status=status,
        details=details,
    )


class WhatsAppClient:
    """Thin wrapper over the Cloud API endpoints used by the adapter."""

    def __init__(
        self,
        access_token: str,
        phone_number_id: str,
        *,
        waba_id: str = '',
        graph_api_version: str = '',
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        self.access_token = access_token
        self.phone_number_id = phone_number_id
        self.waba_id = waba_id
        self.graph_api_version = (graph_api_version or DEFAULT_GRAPH_API_VERSION).strip().strip('/')
        self.timeout = timeout

    @property
    def session(self) -> aiohttp.ClientSession:
        # The shared pool reuses one TLS context; a per-call session costs ~270MB
        # of allocations and trips the unclosed-session log gate.
        return httpclient.get_session(trust_env=True)

    def _url(self, path: str) -> str:
        return f'{GRAPH_API_BASE_URL}/{self.graph_api_version}/{path.lstrip("/")}'

    def _headers(self) -> dict[str, str]:
        return {'Authorization': f'Bearer {self.access_token}'}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: typing.Any = None,
        params: dict | None = None,
        data: typing.Any = None,
        timeout: float | None = None,
    ) -> typing.Any:
        kwargs: dict[str, typing.Any] = {
            'headers': self._headers(),
            'timeout': aiohttp.ClientTimeout(total=timeout or self.timeout),
        }
        if json_body is not None:
            kwargs['json'] = json_body
        if params:
            kwargs['params'] = params
        if data is not None:
            kwargs['data'] = data
        async with self.session.request(method, self._url(path), **kwargs) as response:
            raw = await httpclient.read_limited(response, max_bytes=MAX_JSON_RESPONSE_BYTES)
            try:
                body = await asyncio.to_thread(json.loads, raw)
            except ValueError:
                body = None
            if response.status >= 400 or (isinstance(body, dict) and 'error' in body):
                raise error_from_body(body, response.status)
            return body

    async def send_payload(self, payload: dict) -> dict:
        """Send one already-built message payload and return Meta's response."""
        body = await self._request('POST', f'{self.phone_number_id}/messages', json_body=payload)
        return body if isinstance(body, dict) else {}

    async def upload_media(self, content: bytes, filename: str, mime_type: str) -> str:
        """Upload bytes and return the media id used to send the asset."""
        form = aiohttp.FormData()
        form.add_field('messaging_product', 'whatsapp')
        form.add_field('type', mime_type)
        form.add_field('file', content, filename=filename, content_type=mime_type)
        body = await self._request(
            'POST',
            f'{self.phone_number_id}/media',
            data=form,
            timeout=MEDIA_TIMEOUT_SECONDS,
        )
        media_id = str(body.get('id') or '') if isinstance(body, dict) else ''
        if not media_id:
            raise WhatsAppAPIError(0, 'media_upload_failed', 'Meta accepted the upload without a media id')
        return media_id

    async def get_media_info(self, media_id: str) -> dict:
        """Resolve a media id to its short-lived download URL and metadata."""
        body = await self._request(
            'GET',
            str(media_id),
            params={'phone_number_id': self.phone_number_id},
        )
        return body if isinstance(body, dict) else {}

    async def download_media(self, media: dict, *, max_bytes: int) -> tuple[bytes, str]:
        """Download one inbound media object through its media id.

        The URL is always resolved from the Graph API rather than taken from the webhook
        payload, so the access token is never sent to a host the payload chose.
        """
        mime_type = str(media.get('mime_type') or '')
        info = await self.get_media_info(str(media.get('id') or ''))
        url = str(info.get('url') or '')
        mime_type = mime_type or str(info.get('mime_type') or '')
        if not url:
            raise WhatsAppAPIError(0, 'media_not_found', 'Meta returned no download URL for this media')
        async with self.session.get(
            url,
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=MEDIA_TIMEOUT_SECONDS),
        ) as response:
            if response.status >= 400:
                raise WhatsAppAPIError(0, 'media_download_failed', f'Media download returned HTTP {response.status}')
            content = await httpclient.read_limited(response, max_bytes=max_bytes)
            content_type = response.headers.get('Content-Type', 'application/octet-stream').split(';')[0].strip()
            return content, mime_type or content_type

    async def stream_media(self, media_id: str, *, chunk_size: int = 64 * 1024) -> typing.AsyncGenerator[bytes, None]:
        """Yield an inbound asset in chunks so oversized media never lands in memory."""
        info = await self.get_media_info(media_id)
        url = str(info.get('url') or '')
        if not url:
            raise WhatsAppAPIError(0, 'media_not_found', 'Meta returned no download URL for this media')
        async with self.session.get(
            url,
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=MEDIA_TIMEOUT_SECONDS),
        ) as response:
            if response.status >= 400:
                raise WhatsAppAPIError(0, 'media_download_failed', f'Media download returned HTTP {response.status}')
            async for chunk in response.content.iter_chunked(chunk_size):
                yield chunk

    async def mark_as_read(self, message_id: str) -> dict:
        body = await self._request(
            'POST',
            f'{self.phone_number_id}/messages',
            json_body={'messaging_product': 'whatsapp', 'status': 'read', 'message_id': str(message_id)},
        )
        return body if isinstance(body, dict) else {}

    async def get_phone_number_info(self) -> dict:
        body = await self._request(
            'GET',
            self.phone_number_id,
            params={'fields': 'display_phone_number,verified_name,quality_rating'},
        )
        return body if isinstance(body, dict) else {}

    async def get_business_profile(self) -> dict:
        body = await self._request(
            'GET',
            f'{self.phone_number_id}/whatsapp_business_profile',
            params={'fields': 'about,address,description,email,profile_picture_url,websites,vertical'},
        )
        return body if isinstance(body, dict) else {}

    async def list_templates(self, limit: int = 100) -> dict:
        if not self.waba_id:
            raise WhatsAppAPIError(0, 'missing_waba_id', 'Listing templates requires the WhatsApp Business Account id')
        body = await self._request(
            'GET',
            f'{self.waba_id}/message_templates',
            params={'limit': max(1, min(int(limit or 100), 100)), 'fields': 'name,language,status,category'},
        )
        return body if isinstance(body, dict) else {}
