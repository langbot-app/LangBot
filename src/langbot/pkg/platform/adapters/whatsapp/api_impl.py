"""Optional universal APIs for the WhatsApp adapter.

Everything WhatsApp cannot do keeps the base class default, which raises
``NotSupportedError``. Only media upload and deferred media streaming are real.
"""

from __future__ import annotations

import mimetypes
import typing

from .errors import NotSupportedError


class WhatsAppAPIMixin:
    """The universal APIs WhatsApp supports beyond send and reply."""

    async def upload_file(self, file_data: bytes, filename: str) -> str:
        """Upload bytes and return the media id used to send the asset."""
        mime_type = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
        return await self.client.upload_media(file_data, filename, mime_type)

    async def open_file_stream(self, file_id: str) -> typing.AsyncGenerator[bytes, None]:
        """Stream an inbound asset that was too large to inline when it arrived."""
        async for chunk in self.client.stream_media(str(file_id)):
            yield chunk

    async def get_file_url(self, file_id: str) -> str:
        # The download URL only lives for five minutes and still needs the access
        # token, so handing it to a plain HTTP client would always fail.
        raise NotSupportedError('get_file_url:whatsapp_media_url_requires_the_access_token')
