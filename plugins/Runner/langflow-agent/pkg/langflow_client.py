"""Langflow API client for Runner.

This module provides a minimal Langflow API client that doesn't depend on LangBot internals.
"""

from __future__ import annotations

import json
import logging
import typing
import uuid

import httpx

from pkg.deadline import deadline
from pkg.endpoint import endpoint
from pkg.http_limits import limited_body, limited_lines, limited_post

logger = logging.getLogger(__name__)


class LangflowAPIError(Exception):
    """Langflow API error."""

    def __init__(self, message: str, code: str = 'langflow.api_error'):
        self.message = message
        self.code = code
        super().__init__(message)


class LangflowConfigError(Exception):
    """Langflow configuration error."""

    def __init__(self, message: str, code: str = 'langflow.config_invalid'):
        self.message = message
        self.code = code
        super().__init__(message)


class AsyncLangflowClient:
    """Minimal Langflow API client for Runner.

    Supports:
    - /api/v1/run/{flow_id} endpoint for flow execution
    - Streaming (SSE) and non-streaming responses
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = 'http://localhost:7860',
        timeout: float = 120.0,
    ):
        self.api_key = api_key
        self.base_url = endpoint(base_url).rstrip('/')
        self.timeout = timeout

    def _get_headers(self) -> dict[str, str]:
        """Get common request headers."""
        return {
            'Content-Type': 'application/json',
            'x-api-key': self.api_key,
        }

    def _build_payload(
        self,
        input_value: str,
        input_type: str = 'chat',
        output_type: str = 'chat',
        tweaks: dict[str, typing.Any] = None,
        session_id: str = None,
    ) -> dict[str, typing.Any]:
        """Build request payload for Langflow API."""
        payload = {
            'output_type': output_type,
            'input_type': input_type,
            'input_value': input_value,
        }

        if session_id:
            payload['session_id'] = session_id
        else:
            payload['session_id'] = str(uuid.uuid4())

        if tweaks:
            payload['tweaks'] = tweaks

        return payload

    @deadline
    async def run_flow(
        self,
        flow_id: str,
        input_value: str,
        input_type: str = 'chat',
        output_type: str = 'chat',
        tweaks: dict[str, typing.Any] = None,
        session_id: str = None,
        stream: bool = True,
    ) -> typing.AsyncGenerator[dict[str, typing.Any], None]:
        """Run a Langflow flow.

        Yields SSE events as dicts when streaming, or a single result dict when not streaming.

        Args:
            flow_id: The Langflow flow ID
            input_value: The input text to send to the flow
            input_type: Input type (default: "chat")
            output_type: Output type (default: "chat")
            tweaks: Optional tweaks configuration
            session_id: Optional session ID for stateful sessions
            stream: Whether to use streaming mode

        Yields:
            Parsed event data as dict
        """
        url = f'{self.base_url}/api/v1/run/{flow_id}'
        payload = self._build_payload(
            input_value=input_value,
            input_type=input_type,
            output_type=output_type,
            tweaks=tweaks,
            session_id=session_id,
        )

        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            try:
                if stream:
                    async with client.stream(
                        'POST',
                        url,
                        headers=self._get_headers(),
                        json=payload,
                    ) as response:
                        if response.status_code != 200:
                            await limited_body(response, LangflowAPIError)
                            raise LangflowAPIError(
                                f'Langflow API error: {response.status_code}',
                                code='langflow.http_error',
                            )

                        async for line in limited_lines(response, LangflowAPIError):
                            data = line.removeprefix('data:').strip()
                            if not data:
                                continue
                            try:
                                event = json.loads(data)
                            except ValueError:
                                logger.warning('Failed to parse Langflow SSE data')
                                continue
                            if isinstance(event, dict):
                                yield event
                else:
                    # Non-streaming mode
                    response = await limited_post(
                        client,
                        url,
                        LangflowAPIError,
                        headers=self._get_headers(),
                        json=payload,
                    )

                    if response.status_code != 200:
                        raise LangflowAPIError(
                            f'Langflow API error: {response.status_code}',
                            code='langflow.http_error',
                        )

                    try:
                        result = response.json()
                    except ValueError:
                        raise LangflowAPIError(
                            'Langflow response is not valid JSON', code='langflow.api_error'
                        ) from None
                    if not isinstance(result, dict):
                        raise LangflowAPIError('Langflow response is not an object', code='langflow.api_error')
                    yield result

            except httpx.TimeoutException:
                raise LangflowAPIError(
                    f'Langflow API request timed out after {self.timeout}s',
                    code='langflow.timeout',
                ) from None
            except httpx.HTTPStatusError as e:
                raise LangflowAPIError(
                    f'Langflow HTTP error: {e.response.status_code}',
                    code='langflow.http_error',
                ) from None


def extract_message_from_response(response_data: dict[str, typing.Any]) -> str:
    """Extract message text from Langflow API response.

    Langflow response structure:
    - outputs[0].outputs[0].outputs.message.message (primary path)
    - messages[0].message (fallback path)

    Args:
        response_data: Parsed JSON response from Langflow API

    Returns:
        Extracted message text, or empty string if not found
    """
    outputs = response_data.get('outputs')
    if isinstance(outputs, list) and outputs and isinstance(outputs[0], dict):
        outputs = outputs[0].get('outputs')
        if isinstance(outputs, list) and outputs and isinstance(outputs[0], dict):
            inner = outputs[0].get('outputs')
            message = inner.get('message') if isinstance(inner, dict) else None
            if isinstance(message, dict):
                text = message.get('message')
                if isinstance(text, str) and text:
                    return text

    messages = response_data.get('messages')
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        text = messages[0].get('message')
        if isinstance(text, str):
            return text
    return ''
