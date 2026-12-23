"""Dify Service API client for Runner.

This module provides a minimal Dify API client that doesn't depend on LangBot internals.
"""

from __future__ import annotations

import contextlib
import json
import logging
import mimetypes
import typing
import uuid
from urllib.parse import urlsplit

import httpx
from pkg.deadline import deadline
from pkg.endpoint import endpoint
from pkg.http_limits import (
    MAX_LINE_CHARS,
    MAX_STREAM_BUDGET_BYTES,
    MAX_STREAM_BYTES,
    limited_body,
    limited_bytes,
    limited_lines,
    limited_post,
)
from pkg.request_log import redact, redacted_target

logger = logging.getLogger(__name__)


class DifyAPIError(Exception):
    """Dify API error."""

    def __init__(self, message: str, code: str = "dify.api_error"):
        self.message = message
        self.code = code
        super().__init__(message)


class DifyConfigError(Exception):
    """Dify configuration error."""

    def __init__(self, message: str, code: str = "dify.config_invalid"):
        self.message = message
        self.code = code
        super().__init__(message)


def _event_tool(payload: dict) -> str | None:
    """Return the tool or node a Dify SSE event belongs to, for diagnostics."""
    if payload.get("tool"):
        return str(payload["tool"])[:200]
    data = payload.get("data")
    if isinstance(data, dict) and str(payload.get("event", "")).startswith("node_") and data.get("title"):
        return str(data["title"])[:200]
    return None


async def _iter_sse_json(response, max_stream_bytes: int = MAX_STREAM_BYTES, *, lookup_files=None):
    if getattr(response, "headers", {}).get("content-type", "").split(";", 1)[0].strip().lower() == "application/json":
        try:
            result = json.loads(await limited_body(response, DifyAPIError))
        except ValueError:
            raise DifyAPIError("Dify returned invalid response JSON", code="dify.response_invalid") from None
        if not isinstance(result, dict):
            raise DifyAPIError("Dify returned an invalid message", code="dify.response_invalid")
        if isinstance(result.get("data"), dict) and "outputs" in result["data"]:
            yield {**result, "event": "workflow_finished"}
        elif "answer" in result or "message_files" in result:
            yield {**result, "event": "message"}
            files = result.get("message_files")
            if files is None and lookup_files is not None:
                files = await lookup_files(result)
            yield {**result, "event": "message_end", "files": files or []}
        elif result.get("event") == "error":
            yield result
        else:
            raise DifyAPIError("Dify returned an unrecognized response", code="dify.response_invalid")
        return
    # The default budget keeps the native 1 MiB event cap; a raised budget lifts
    # it proportionally so one large tool observation can still pass.
    max_line_bytes = max(MAX_LINE_CHARS, max_stream_bytes // (MAX_STREAM_BYTES // MAX_LINE_CHARS))
    lines = limited_lines(response, DifyAPIError, max_stream_bytes, max_line_bytes)
    last_event = None
    last_tool = None
    while True:
        try:
            line = await anext(lines)
        except StopAsyncIteration:
            return
        except DifyAPIError as exc:
            context = f"last event: {last_event or 'none'}"
            if last_tool:
                context += f", last tool: {last_tool}"
            logger.warning("Dify stream stopped by the plugin byte budget: %s (%s)", exc.message, context)
            raise DifyAPIError(f"{exc.message} ({context})", code="dify.stream_limit_exceeded") from None
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            payload = json.loads(data)
        except ValueError:
            raise DifyAPIError("Dify SSE data is not valid JSON", code="dify.response_invalid") from None
        if not isinstance(payload, dict):
            raise DifyAPIError("Dify SSE event is not a JSON object", code="dify.response_invalid")
        last_event = str(payload.get("event") or last_event or "")[:100] or None
        last_tool = _event_tool(payload) or last_tool
        yield payload


class AsyncDifyClient:
    """Minimal Dify Service API client for Runner.

    Supports:
    - chat-messages (for chat and agent app types)
    - workflows/run (for workflow app type)
    - file upload (for multimodal input)
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.dify.ai/v1",
        timeout: float = 30.0,
        max_stream_bytes: int = MAX_STREAM_BYTES,
    ):
        if not isinstance(max_stream_bytes, int) or not 0 < max_stream_bytes <= MAX_STREAM_BUDGET_BYTES:
            raise ValueError(f"max_stream_bytes must be between 1 byte and {MAX_STREAM_BUDGET_BYTES} bytes")
        self.api_key = api_key
        self.base_url = endpoint(base_url).rstrip("/")
        self.timeout = timeout
        self.max_stream_bytes = max_stream_bytes
        self.response_mode = "streaming"

    async def _current_message_files(self, client, reply, user):
        # Some blocking Dify versions expose output files only in the chat history.
        # Never infer ownership from the newest row in a busy group.
        message = reply.get("message_id") or reply.get("id")
        conversation = reply.get("conversation_id")
        try:
            uuid.UUID(str(message))
            uuid.UUID(str(conversation))
        except ValueError:
            return []
        try:
            async with client.stream(
                "GET",
                "/messages",
                params={"conversation_id": conversation, "user": user, "limit": 20},
                headers={"Authorization": f"Bearer {self.api_key}"},
            ) as response:
                response.raise_for_status()
                page = json.loads(await limited_body(response, DifyAPIError))
            for row in page.get("data", []):
                if (
                    isinstance(row, dict)
                    and row.get("id") == message
                    and row.get("conversation_id", conversation) == conversation
                ):
                    return row.get("message_files") or []
        except (httpx.HTTPError, ValueError, DifyAPIError, AttributeError):
            # The text in a successful blocking response is independently usable.
            pass
        if not reply.get("answer"):
            raise DifyAPIError("Could not resolve files for the completed Dify message", code="dify.output_missing")
        return []

    @deadline
    async def chat_messages(
        self,
        inputs: dict[str, typing.Any],
        query: str,
        user: str,
        conversation_id: str = "",
        files: list[dict[str, typing.Any]] = None,
    ) -> typing.AsyncGenerator[dict[str, typing.Any], None]:
        """Send chat message with streaming response.

        Yields SSE events as dicts.
        """
        files = files or []

        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            trust_env=False,
        ) as client:
            payload = {
                "inputs": inputs,
                "query": query,
                "user": user,
                "response_mode": self.response_mode,
                "conversation_id": conversation_id,
                "files": files,
            }

            try:
                async with client.stream(
                    "POST",
                    "/chat-messages",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                ) as response:
                    if response.status_code != 200:
                        error_body = await limited_body(response, DifyAPIError)
                        error_text = error_body.decode("utf-8", errors="replace")
                        raise DifyAPIError(
                            f"Dify API error: {response.status_code} - {error_text[:200]}",
                            code="dify.http_error",
                        )

                    lookup_files = None
                    if (
                        self.response_mode == "blocking"
                        and getattr(getattr(self, "file_outputs", None), "outputs", None) is not None
                    ):

                        async def lookup_files(reply):
                            return await self._current_message_files(client, reply, user)

                    async for event in _iter_sse_json(response, self.max_stream_bytes, lookup_files=lookup_files):
                        yield event
            except httpx.TimeoutException:
                raise DifyAPIError(
                    f"Dify API request timed out after {self.timeout}s",
                    code="dify.timeout",
                ) from None
            except httpx.HTTPStatusError as e:
                raise DifyAPIError(
                    f"Dify HTTP error: {e.response.status_code}",
                    code="dify.http_error",
                ) from None

    @deadline
    async def workflow_run(
        self,
        inputs: dict[str, typing.Any],
        user: str,
        files: list[dict[str, typing.Any]] = None,
    ) -> typing.AsyncGenerator[dict[str, typing.Any], None]:
        """Run workflow with streaming response.

        Yields SSE events as dicts.
        """
        files = files or []

        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            trust_env=False,
        ) as client:
            payload = {
                "inputs": inputs,
                "user": user,
                "response_mode": self.response_mode,
                "files": files,
            }

            try:
                async with client.stream(
                    "POST",
                    "/workflows/run",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                ) as response:
                    if response.status_code != 200:
                        error_body = await limited_body(response, DifyAPIError)
                        error_text = error_body.decode("utf-8", errors="replace")
                        raise DifyAPIError(
                            f"Dify API error: {response.status_code} - {error_text[:200]}",
                            code="dify.http_error",
                        )

                    async for event in _iter_sse_json(response, self.max_stream_bytes):
                        yield event
            except httpx.TimeoutException:
                raise DifyAPIError(
                    f"Dify API request timed out after {self.timeout}s",
                    code="dify.timeout",
                ) from None
            except httpx.HTTPStatusError as e:
                raise DifyAPIError(
                    f"Dify HTTP error: {e.response.status_code}",
                    code="dify.http_error",
                ) from None

    @deadline
    async def workflow_submit(
        self,
        form_token: str,
        workflow_run_id: str,
        inputs: dict[str, typing.Any],
        user: str,
        action: str = "",
    ) -> typing.AsyncGenerator[dict[str, typing.Any], None]:
        """Submit human input and stream the resumed workflow events."""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout,
                trust_env=False,
            ) as client:
                async with contextlib.AsyncExitStack() as stack:
                    # The form token alone submits the form through Dify's web API.
                    form_target = redact(self.base_url, urlsplit(self.base_url).path + "/form/human_input/[redacted]")
                    with redacted_target(form_target):
                        response = await stack.enter_async_context(
                            client.stream(
                                "POST",
                                f"/form/human_input/{form_token}",
                                headers=headers,
                                json={"inputs": inputs, "user": user, "action": action},
                            )
                        )
                    if not response.is_success:
                        body = await limited_body(response, DifyAPIError)
                        raise DifyAPIError(
                            f"Dify API error: {response.status_code} - {body.decode('utf-8', errors='replace')[:200]}",
                            code="dify.http_error",
                        )

                    content_type = response.headers.get("content-type", "").lower()
                    if content_type.split(";", 1)[0].strip() == "text/event-stream":
                        async for event in _iter_sse_json(response, self.max_stream_bytes):
                            yield event
                        return
                    await limited_body(response, DifyAPIError)

                async with client.stream(
                    "GET",
                    f"/workflow/{workflow_run_id}/events",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    params={"user": user},
                ) as event_response:
                    if not event_response.is_success:
                        body = await limited_body(event_response, DifyAPIError)
                        raise DifyAPIError(
                            f"Dify API error: {event_response.status_code} - "
                            f"{body.decode('utf-8', errors='replace')[:200]}",
                            code="dify.http_error",
                        )
                    async for event in _iter_sse_json(event_response, self.max_stream_bytes):
                        yield event
        except httpx.TimeoutException:
            raise DifyAPIError(
                f"Dify API request timed out after {self.timeout}s",
                code="dify.timeout",
            ) from None

    @deadline
    async def download_file(self, url: str) -> tuple[bytes, str]:
        """Stage an explicitly supplied HTTP file URL, never a local path."""
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise DifyAPIError("Input file URL must use HTTP or HTTPS", code="dify.input_error")
        endpoint(url, query=True)
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False, follow_redirects=False) as client:
                async with contextlib.AsyncExitStack() as stack:
                    # Input file URLs may be signed in their path or query.
                    with redacted_target(redact(url)):
                        response = await stack.enter_async_context(client.stream("GET", url))
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in limited_bytes(response, DifyAPIError):
                        body.extend(chunk)
                        if len(body) > 10 * 1024 * 1024:
                            raise DifyAPIError("Dify input file exceeds the size limit", code="dify.input_error")
                    mime = (
                        response.headers.get("content-type")
                        or mimetypes.guess_type(url)[0]
                        or "application/octet-stream"
                    )
                    return bytes(body), mime
        except httpx.HTTPError:
            # URLs and transport exception details may contain signed credentials.
            raise DifyAPIError("Dify input file download failed", code="dify.input_error") from None

    @deadline
    async def upload_file(
        self,
        file_name: str,
        file_bytes: bytes,
        content_type: str,
        user: str,
    ) -> dict[str, typing.Any]:
        """Upload file to Dify and return file info with id."""
        if len(file_bytes) > 10 * 1024 * 1024:
            raise DifyAPIError("Dify upload exceeds the size limit", code="dify.input_error")
        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            trust_env=False,
        ) as client:
            files = {"file": (file_name, file_bytes, content_type)}
            data = {"user": user}

            try:
                response = await limited_post(
                    client,
                    "/files/upload",
                    DifyAPIError,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    files=files,
                    data=data,
                )

                if response.status_code not in (200, 201):
                    error_text = response.text[:200]
                    raise DifyAPIError(
                        f"Dify file upload failed: {response.status_code} - {error_text}",
                        code="dify.http_error",
                    )

                try:
                    payload = response.json()
                except (ValueError, UnicodeDecodeError):
                    raise DifyAPIError("Dify upload response is not valid JSON", code="dify.response_invalid") from None
                if isinstance(payload, dict):
                    payload = payload.get("data", payload)
                if not isinstance(payload, dict) or not isinstance(payload.get("id"), str) or not payload["id"]:
                    raise DifyAPIError("Dify upload response has no valid file id", code="dify.response_invalid")
                return payload
            except httpx.TimeoutException:
                raise DifyAPIError(
                    f"Dify file upload timed out after {self.timeout}s",
                    code="dify.timeout",
                ) from None


def extract_text_from_output(value: typing.Any) -> str:
    """Extract text content from Dify output payload."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        # Try to parse as JSON to extract content field
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("content"), str):
                return parsed["content"]
        except json.JSONDecodeError:
            pass
        return value
    if isinstance(value, dict):
        content = value.get("content")
        if isinstance(content, str):
            return content
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def extract_workflow_outputs(outputs: typing.Any) -> str:
    """Extract text output from workflow outputs dict or value."""
    if not outputs:
        return ""
    if isinstance(outputs, str):
        return extract_text_from_output(outputs)
    if not isinstance(outputs, dict):
        return str(outputs)

    # Check common output variable names in order of preference
    for key in ("summary", "answer", "result", "text", "output", "response", "content"):
        if key in outputs and outputs[key]:
            extracted = extract_text_from_output(outputs[key])
            if extracted:
                return extracted

    # If exactly one output field exists, return it
    if len(outputs) == 1:
        val = next(iter(outputs.values()))
        return extract_text_from_output(val)

    # If multiple custom fields exist, look for any non-empty string value
    for val in outputs.values():
        if isinstance(val, str) and val.strip():
            return extract_text_from_output(val)

    # Fallback to JSON-encoded outputs
    return json.dumps(outputs, ensure_ascii=False)


def process_thinking_content(content: str, remove_think: bool = False) -> tuple[str, str]:
    """Process thinking content (reasoning tags) in Dify responses.

    Args:
        content: Original content
        remove_think: Whether to remove thinking tags

    Returns:
        (processed_content, thinking_content)
    """
    import re

    thinking_content = ""
    if content and "<think>" in content and "</think>" in content:
        think_pattern = r"<think>(.*?)</think>"
        think_matches = re.findall(think_pattern, content, re.DOTALL)
        if think_matches:
            thinking_content = "\n".join(think_matches)
            content = re.sub(think_pattern, "", content, flags=re.DOTALL).strip()

    if remove_think:
        # Never expose an unfinished reasoning block while streaming or pausing.
        if "<think>" in content:
            content = content.split("<think>", 1)[0].rstrip()
        return content, ""
    else:
        if thinking_content:
            content = f"<think>\n{thinking_content}\n</think>\n{content}".strip()
        return content, thinking_content
