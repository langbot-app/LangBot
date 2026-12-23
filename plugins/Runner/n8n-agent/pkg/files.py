"""Recognize n8n webhook file responses. Only explicit binary data carries bytes."""

from __future__ import annotations

import base64
import binascii
import mimetypes
from email.message import Message


def response_file(headers):
    metadata = Message()
    metadata["Content-Type"] = headers.get("Content-Type", "application/json")
    metadata["Content-Disposition"] = headers.get("Content-Disposition", "")
    mime = metadata.get_content_type()
    if metadata.get_content_disposition() != "attachment" and not (
        mime.startswith(("image/", "audio/", "video/", "application/vnd."))
        or mime
        in {
            "application/pdf",
            "application/zip",
            "application/octet-stream",
            "application/gzip",
            "text/csv",
            "text/tab-separated-values",
            "application/msword",
        }
    ):
        return None
    # n8n's Binary File response can supply only a MIME type. Supply a name then.
    return metadata.get_filename() or "output" + (mimetypes.guess_extension(mime) or ".bin"), mime


def has_binary_files(item):
    fields = item.get("binary") if isinstance(item, dict) else None
    return (
        isinstance(fields, dict)
        and bool(fields)
        and any(
            isinstance(record, dict)
            and isinstance(record.get("mimeType"), str)
            and ("data" in record or "id" in record)
            for record in fields.values()
        )
    )


def files_from_item(item):
    """n8n's binary.<property> object must contain inline base64, not a storage ID."""
    if not isinstance(item, dict) or not isinstance(item.get("binary"), dict):
        return
    for field, record in item["binary"].items():
        if not isinstance(record, dict) or "data" not in record:
            raise ValueError("n8n binary data must be inline or returned as a Binary File response")
        value, mime = record["data"], record.get("mimeType")
        if not isinstance(value, str) or not isinstance(mime, str) or not mime:
            raise ValueError("Invalid n8n binary item")
        try:
            content = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("n8n must return inline binary data or a Binary File response") from None
        # The HTTP JSON envelope is bounded before decoding.
        yield {
            "filename": record.get("fileName") or str(field),
            "mime_type": mime,
            "content": content,
            "source_id": str(field),
        }
