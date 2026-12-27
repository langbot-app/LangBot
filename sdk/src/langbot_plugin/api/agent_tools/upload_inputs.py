"""Normalize multimodal Runner inputs before provider-specific uploads."""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
from typing import NamedTuple

from .output_delivery import MAX_FILE_BYTES
from .remote_outputs import _read_remote_inputs

logger = logging.getLogger(__name__)
_BINARY = "application/octet-stream"


class UploadInputError(ValueError):
    """An input error safe for a Runner to report as its own upload error."""


class UploadInput(NamedTuple):
    kind: str | None
    name: str | None
    mime_type: str | None
    content: str | bytes | bytearray | None
    url: str | None = None

    def decode(self) -> bytes | None:
        """Bound inline inputs before allocation and after decoding, including UTF-8."""
        value = self.content
        if isinstance(value, str):
            start = value.find(",") + 1 if value.startswith("data:") else 0
            if len(value) - start > 4 * ((MAX_FILE_BYTES + 2) // 3) + 4:
                raise UploadInputError("Input attachment exceeds the 10 MiB size limit")
            try:
                value = base64.b64decode(value[start:], validate=True)
            except ValueError:
                # Older senders also used the content field for plain text.
                if len(value) > MAX_FILE_BYTES:
                    raise UploadInputError(
                        "Input attachment exceeds the 10 MiB size limit"
                    ) from None
                value = value.encode("utf-8")
        if not isinstance(value, (bytes, bytearray)):
            return None
        if len(value) > MAX_FILE_BYTES:
            raise UploadInputError("Input attachment exceeds the 10 MiB size limit")
        return bytes(value)


def _get(item, name):
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)


def _inline_inputs(message, include_file_urls):
    """Keep order and repeated positions, omitting only copies in the other view."""
    uploads = []
    payloads = []
    for item in message.attachments or ():
        value, url = _get(item, "content"), _get(item, "url")
        if value or url:
            payloads.append(value or url)
            uploads.append(
                UploadInput(
                    _get(item, "type") or _get(item, "artifact_type"),
                    _get(item, "name"),
                    _get(item, "content_type") or _get(item, "mime_type"),
                    value,
                    url,
                )
            )
    for item in message.contents or ():
        kind = _get(item, "type")
        if kind == "file_url" and include_file_urls:
            url = _get(item, "file_url")
            if url not in payloads:
                uploads.append(
                    UploadInput(
                        "file", _get(item, "file_name") or "file", None, None, url
                    )
                )
        elif kind in ("image_base64", "file_base64"):
            value = _get(item, kind)
            if value in payloads:
                continue
            image = kind == "image_base64"
            mime = "image/jpeg" if image else _BINARY
            if (
                isinstance(value, str)
                and value.startswith("data:")
                and ";base64," in value
            ):
                mime = value[5 : value.index(";base64,")] or mime
            uploads.append(
                UploadInput(
                    "image_base64" if image else "file",
                    None if image else _get(item, "file_name") or "file",
                    mime,
                    value,
                )
            )
    return uploads


async def upload_inputs(
    ctx, *, include_file_urls=False, fallback_mime=None
) -> list[UploadInput]:
    """Prepare a provider upload list. Skip unreadable refs without trusting previews.

    Each Host read is independent so one unavailable attachment cannot discard its
    siblings. The SDK never opens an inline URL or a local path. If the Host
    omits MIME, an explicit fallback takes precedence over descriptor metadata.
    """
    items = ctx.input.attachments or ()
    caps = getattr(getattr(ctx, "context", None), "available_apis", None)
    if not getattr(caps, "input_attachments", False) or not any(
        _get(item, "ref") for item in items
    ):
        return _inline_inputs(ctx.input, include_file_urls)

    uploads = []
    for item in items:
        if not (ref := _get(item, "ref")):
            continue
        try:
            (file,) = await _read_remote_inputs(
                ctx,
                [item],
                MAX_FILE_BYTES,
                fallback_name=item.type or "file",
                fallback_mime=fallback_mime,
            )
        except Exception as exc:
            logger.warning("Skipping input attachment %s (%s)", ref, type(exc).__name__)
            continue
        if not file.content:
            continue
        name = file.name
        if not os.path.splitext(name)[1]:
            name += mimetypes.guess_extension(file.mime_type) or ""
        kind = "image" if file.mime_type.startswith("image/") else "file"
        uploads.append(UploadInput(kind, f"{ref}_{name}", file.mime_type, file.content))
    return uploads
