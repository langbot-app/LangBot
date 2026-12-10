"""Dify's assistant-owned file events and immutable, signed delivery URLs."""

from __future__ import annotations

import asyncio
import mimetypes
import re
from email.message import Message
from pathlib import PurePosixPath
from urllib.parse import urlsplit

import httpx

from .dify_client import DifyAPIError

_ID = r"(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"
_FILE_PATH = re.compile(rf"/files/(?:tools/{_ID}(?:\.[A-Za-z0-9]{{1,12}})?|{_ID}/(?:image|file)-preview)")


class DifyOutputs:
    def __init__(self, api_url, timeout, outputs):
        self.origin = httpx.URL(api_url).copy_with(path="/", query=None)
        self.timeout = timeout
        self.outputs = outputs
        self.pending = {}
        self.terminal = False

    def _record(self, item, *, output=False):
        if self.outputs is None or not isinstance(item, dict) or item.get("belongs_to") == "user":
            return
        url = item.get("url")
        if not isinstance(url, str) or not url:
            return
        parsed = urlsplit(url)
        # Older message_end files can include the user's own attachments, with no owner marker.
        if (
            not output
            and item.get("belongs_to") != "assistant"
            and item.get("transfer_method") != "tool_file"
            and parsed.path not in self.pending
        ):
            return
        address = self.origin.join(url)
        if (
            not _FILE_PATH.fullmatch(parsed.path)
            or parsed.fragment
            or address.userinfo
            or (address.scheme, address.host, address.port) != (self.origin.scheme, self.origin.host, self.origin.port)
        ):
            raise DifyAPIError(
                "Dify returned a file outside its configured file service", code="dify.output_file_origin"
            )
        if len(self.pending) >= 100 and parsed.path not in self.pending:
            raise DifyAPIError("Dify returned too many files", code="dify.output_limit")
        previous = self.pending.get(parsed.path, {})
        self.pending[parsed.path] = {
            "url": address,
            "filename": item.get("filename") or previous.get("filename"),
            "mime_type": item.get("mime_type") or previous.get("mime_type"),
        }

    def observe(self, event):
        kind = event.get("event")
        if kind == "message_file" and event.get("belongs_to") == "assistant":
            self.terminal = False
            self._record(event, output=True)
        if kind == "message_end":
            for item in event.get("files") or event.get("message_files") or []:
                self._record(item)
            self.terminal = True
        if kind != "workflow_finished":
            return event
        data = event.get("data") or {}
        if data.get("error") or data.get("status") != "succeeded":
            if self.outputs is not None and (self.pending or self._workflow_files(data)):
                raise DifyAPIError("Dify workflow did not complete its output files", code="dify.output_incomplete")
        clean = dict(data.get("outputs") or {}) if isinstance(data.get("outputs"), dict) else None
        for key, records in self._workflow_files(data):
            for record in records:
                self._record(record, output=True)
            if clean is not None:
                clean.pop(key, None)
        self.terminal = True
        return {**event, "data": {**data, "outputs": clean}} if clean is not None else event

    @staticmethod
    def _workflow_files(data):
        fields = data.get("outputs")
        results = []
        if isinstance(fields, dict):
            for key, value in fields.items():
                records = value if isinstance(value, list) else [value]
                if records and all(
                    isinstance(r, dict) and r.get("dify_model_identity") == "__dify__file__" for r in records
                ):
                    results.append((key, records))
        return results

    async def finish_files(self):
        if not self.pending:
            return
        if not self.terminal:
            raise DifyAPIError("Dify file stream ended before a terminal event", code="dify.output_incomplete")
        from langbot_plugin.api.agent_tools.remote_outputs import read_output_bytes

        # Signed Dify paths need no API key. Never send chat credentials or follow redirects.
        async with (
            asyncio.timeout(self.timeout),
            httpx.AsyncClient(trust_env=False, timeout=self.timeout, follow_redirects=False) as client,
        ):
            for path, file in self.pending.items():
                try:
                    async with client.stream("GET", file["url"], headers={"Accept-Encoding": "identity"}) as response:
                        if response.status_code != 200:
                            raise DifyAPIError(
                                f"Dify file download failed (HTTP {response.status_code})", code="dify.output_download"
                            )
                        mime = (
                            file["mime_type"]
                            or response.headers.get("content-type", "application/octet-stream").split(";")[0]
                        )
                        headers = Message()
                        headers["Content-Disposition"] = response.headers.get("content-disposition", "")
                        name = file["filename"] or headers.get_filename()
                        if not name:
                            name = (
                                PurePosixPath(path).name
                                if "/tools/" in path
                                else "output" + (mimetypes.guess_extension(mime) or ".bin")
                            )
                        content = await read_output_bytes(response)
                    await self.outputs.add(name, content, mime_type=mime, source_id=path)
                except DifyAPIError:
                    raise
                except Exception:
                    raise DifyAPIError(
                        "Dify file download or registration failed", code="dify.output_download"
                    ) from None
