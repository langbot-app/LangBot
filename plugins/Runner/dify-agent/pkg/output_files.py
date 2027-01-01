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


def _effective_port(url: httpx.URL) -> int | None:
    if url.port is not None:
        return url.port
    if url.scheme == "https":
        return 443
    if url.scheme == "http":
        return 80
    return None


def _api_prefix(api_url: str) -> str:
    path = urlsplit(str(httpx.URL(api_url))).path.rstrip("/")
    if path == "/v1":
        return ""
    if path.endswith("/v1"):
        return path[:-3]
    return path


class DifyOutputs:
    def __init__(self, api_url, timeout, outputs):
        base_url = httpx.URL(api_url)
        self.origin = base_url.copy_with(path="/", query=None, fragment=None)
        self.prefix = _api_prefix(api_url)
        self.timeout = timeout
        self.outputs = outputs
        self.pending = {}
        self.terminal = False

    def _canonical_file_path(self, raw_path: str) -> tuple[str, str] | None:
        if self.prefix:
            if raw_path.startswith(self.prefix + "/files/"):
                suffix = raw_path[len(self.prefix) :]
            elif raw_path.startswith("/files/"):
                suffix = raw_path
            else:
                return None
        else:
            suffix = raw_path
        if not _FILE_PATH.fullmatch(suffix):
            return None
        return self.prefix + suffix, suffix

    def _record(self, item, *, output=False):
        if self.outputs is None or not isinstance(item, dict) or item.get("belongs_to") == "user":
            return
        url = item.get("url")
        if not isinstance(url, str) or not url:
            return
        owned = output or item.get("belongs_to") == "assistant" or item.get("transfer_method") == "tool_file"
        try:
            parsed = urlsplit(url)
        except ValueError:
            if not owned:
                return
            raise DifyAPIError(
                "Dify returned a file outside its configured file service", code="dify.output_file_origin"
            ) from None
        resolved = self._canonical_file_path(parsed.path)
        target_path, suffix = resolved if resolved is not None else (None, None)
        # Older message_end files can include the user's own attachments, with no owner marker.
        if not owned and (target_path is None or target_path not in self.pending):
            return
        if url != url.strip() or url.startswith("//") or "#" in url or parsed.fragment or target_path is None:
            raise DifyAPIError(
                "Dify returned a file outside its configured file service", code="dify.output_file_origin"
            )
        try:
            if parsed.username is not None or parsed.password is not None:
                raise ValueError("userinfo not allowed")
            if parsed.scheme or parsed.netloc:
                parsed_url = httpx.URL(url)
                if parsed_url.userinfo or (
                    parsed_url.scheme,
                    parsed_url.host,
                    _effective_port(parsed_url),
                ) != (self.origin.scheme, self.origin.host, _effective_port(self.origin)):
                    raise ValueError("origin mismatch")
            relative = target_path + (f"?{parsed.query}" if parsed.query else "")
            address = self.origin.join(relative)
            if (
                address.userinfo
                or (address.scheme, address.host, _effective_port(address))
                != (self.origin.scheme, self.origin.host, _effective_port(self.origin))
                or address.raw_path.decode("ascii", "ignore").split("?", 1)[0] != target_path
            ):
                raise ValueError("resolved origin or path mismatch")
        except (ValueError, httpx.InvalidURL):
            raise DifyAPIError(
                "Dify returned a file outside its configured file service", code="dify.output_file_origin"
            ) from None
        if len(self.pending) >= 100 and target_path not in self.pending:
            raise DifyAPIError("Dify returned too many files", code="dify.output_limit")
        previous = self.pending.get(target_path, {})
        existing_url = previous.get("url")
        authoritative_url = existing_url if existing_url is not None and (not owned or not parsed.query) else address
        self.pending[target_path] = {
            "url": authoritative_url,
            "suffix": suffix,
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
                # Private publication requires an exact structured output name.
                # Never infer a selected name from a URL or a response header.
                if getattr(self.outputs, "publish", False) is True and (
                    not isinstance(file["filename"], str) or file["filename"] not in self.outputs.publication_names
                ):
                    continue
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
                                if "/tools/" in file["suffix"]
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
