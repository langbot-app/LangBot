"""Deterministic hardening checks for external Runner clients."""

from __future__ import annotations

import asyncio
import importlib
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest


RUNNER_ROOT = Path(__file__).resolve().parents[3] / 'plugins' / 'Runner'


@contextmanager
def load_client(plugin: str, module: str):
    saved = {name: value for name, value in sys.modules.items() if name == 'pkg' or name.startswith('pkg.')}
    for name in saved:
        del sys.modules[name]
    path = RUNNER_ROOT / plugin
    sys.path.insert(0, str(path))
    try:
        yield importlib.import_module(f'pkg.{module}')
    finally:
        sys.path.remove(str(path))
        for name in list(sys.modules):
            if name == 'pkg' or name.startswith('pkg.'):
                del sys.modules[name]
        sys.modules.update(saved)


async def collect(stream):
    return [item async for item in stream]


_ORIG_ASYNC_CLIENT = httpx.AsyncClient


def mock_httpx(monkeypatch, module, response: httpx.Response):
    transport = httpx.MockTransport(lambda request: response)
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kwargs: _ORIG_ASYNC_CLIENT(transport=transport, **kwargs))


@pytest.mark.parametrize('status', [401, 500])
def test_dify_http_errors_do_not_echo_upstream_body(monkeypatch, status):
    with load_client('dify-agent', 'dify_client') as module:
        mock_httpx(
            monkeypatch,
            module,
            httpx.Response(
                status,
                content=b'api_key=upstream-secret bearer very-secret',
                request=httpx.Request('POST', 'https://dify.example'),
            ),
        )
        client = module.AsyncDifyClient('local-secret', base_url='https://dify.example/v1')

        with pytest.raises(module.DifyAPIError) as caught:
            asyncio.run(collect(client.chat_messages({}, 'hello', 'user', conversation_id='old')))

        assert 'upstream-secret' not in str(caught.value)
        assert 'very-secret' not in str(caught.value)
        assert str(status) in str(caught.value)


def test_dify_stale_conversation_marker_is_classified_without_body_leak(monkeypatch):
    with load_client('dify-agent', 'dify_client') as module:
        mock_httpx(
            monkeypatch,
            module,
            httpx.Response(
                404,
                content=b'{"message":"Conversation Not Exists","token":"secret"}',
                request=httpx.Request('POST', 'https://dify.example'),
            ),
        )
        client = module.AsyncDifyClient('local-secret', base_url='https://dify.example/v1')

        with pytest.raises(module.DifyAPIError) as caught:
            asyncio.run(collect(client.chat_messages({}, 'hello', 'user', conversation_id='old')))

        assert 'Conversation Not Exists' in str(caught.value)
        assert 'secret' not in str(caught.value)


def test_langflow_errors_and_non_json_responses_are_safe(monkeypatch):
    with load_client('langflow-agent', 'langflow_client') as module:
        mock_httpx(
            monkeypatch,
            module,
            httpx.Response(
                500,
                content=b'authorization bearer upstream-secret',
                request=httpx.Request('POST', 'https://flow'),
            ),
        )
        with pytest.raises(module.LangflowAPIError) as caught:
            asyncio.run(collect(module.AsyncLangflowClient('local-secret').run_flow('flow', 'hello', stream=False)))
        assert 'upstream-secret' not in str(caught.value)

        mock_httpx(
            monkeypatch,
            module,
            httpx.Response(200, content=b'not-json', request=httpx.Request('POST', 'https://flow')),
        )
        with pytest.raises(module.LangflowAPIError, match='valid JSON'):
            asyncio.run(collect(module.AsyncLangflowClient('local-secret').run_flow('flow', 'hello', stream=False)))


class _CozeBody:
    def __init__(self, chunks):
        self.chunks = chunks

    def __aiter__(self):
        async def iterate():
            for chunk in self.chunks:
                yield chunk

        return iterate()


class _CozeResponse:
    status = 200

    def __init__(self, chunks):
        self.content = _CozeBody(chunks)


class _CozeRequest:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *_):
        return None


class _CozeSession:
    closed = False

    def __init__(self, response):
        self.response = response

    def post(self, *args, **kwargs):
        return _CozeRequest(self.response)


@pytest.mark.parametrize(
    ('chunks', 'expected_code'),
    [
        ([b'event: conversation.message.delta\ndata: {"content":', b'"ok"}\n\n'], None),
        ([b'event: conversation.message.delta\ndata: not-json\n\n'], 'coze.response_invalid'),
        ([b'event: conversation.message.delta\ndata: []\n\n'], 'coze.response_invalid'),
    ],
)
def test_coze_sse_handles_arbitrary_chunks_and_malformed_json(chunks, expected_code):
    with load_client('coze-agent', 'coze_client') as module:
        client = module.AsyncCozeClient('local-secret')
        client._session = _CozeSession(_CozeResponse(chunks))
        stream = client.chat_messages('bot', 'user')
        if expected_code is None:
            assert asyncio.run(collect(stream)) == [{'event': 'conversation.message.delta', 'data': {'content': 'ok'}}]
        else:
            with pytest.raises(module.CozeAPIError) as caught:
                asyncio.run(collect(stream))
            assert caught.value.code == expected_code


class _N8nStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


def test_n8n_parser_closes_stream_after_consumption(monkeypatch):
    with load_client('n8n-agent', 'n8n_client') as module:
        body = _N8nStream([b'{"type":"item","content":"ok"}'])
        request = httpx.Request('POST', 'https://n8n.example/webhook/secret')
        response = httpx.Response(200, stream=body, request=request)
        mock_httpx(monkeypatch, module, response)
        client = module.AsyncN8nClient('https://n8n.example/webhook/secret')
        events = asyncio.run(collect(client.call_webhook({})))
        assert events == [{'type': 'item', 'content': 'ok', 'chunk_idx': 1}]
        assert body.closed


def test_n8n_workflow_error_redacts_credential_shaped_detail():
    with load_client('n8n-agent', 'n8n_client') as module:
        detail = module._safe_workflow_detail('provider failed {"token":"upstream-secret"}')
        assert 'upstream-secret' not in detail
        assert 'provider failed' in detail


def test_n8n_protocol_shaped_malformed_response_is_rejected():
    with load_client('n8n-agent', 'n8n_client') as module:
        response = SimpleNamespace()

        async def chunks():
            yield '{"type":"item","content":'

        response.aiter_text = chunks
        response.encoding = 'utf-8'
        with pytest.raises(module.N8nAPIError) as caught:
            asyncio.run(collect(module.AsyncN8nClient('https://n8n.example')._parse_response(response)))
        assert caught.value.code == 'n8n.response_invalid'


def test_deerflow_error_message_does_not_include_body_or_url(monkeypatch):
    with load_client('deerflow-agent', 'deerflow_client') as module:
        mock_httpx(
            monkeypatch,
            module,
            httpx.Response(500, content=b'api_key=upstream-secret', request=httpx.Request('POST', 'https://flow')),
        )
        with pytest.raises(module.DeerFlowAPIError) as caught:
            asyncio.run(module.AsyncDeerFlowClient(api_base='https://flow').create_thread())
        assert 'upstream-secret' not in str(caught.value)
        assert 'https://flow' not in str(caught.value)


def test_weknora_invalid_session_response_does_not_echo_payload(monkeypatch):
    with load_client('weknora-agent', 'weknora_client') as module:
        mock_httpx(
            monkeypatch,
            module,
            httpx.Response(
                200,
                content=b'{"data":{"id":null,"secret":"upstream-secret"}}',
                request=httpx.Request('POST', 'https://weknora'),
            ),
        )
        with pytest.raises(module.WeKnoraAPIError) as caught:
            asyncio.run(module.AsyncWeKnoraClient('local-secret', base_url='https://weknora').create_session())
        assert 'upstream-secret' not in str(caught.value)
