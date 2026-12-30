"""Count wire attempts through the real CLI server and Core/LiteLLM stack."""

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.provider.modelmgr.errors import RequesterError
from langbot.pkg.provider.modelmgr.requesters.litellmchat import LiteLLMRequester
from langbot_plugin.api.entities.builtin.provider.message import Message
from tests.unit_tests.provider.conftest import TEST_EXECUTION_CONTEXT
from tools.base.fake_llm import DEFAULT_SCENARIOS, MockServer


@pytest.fixture(scope='module')
def backend(tmp_path_factory):
    root = Path(__file__).resolve().parents[3]
    directory = tmp_path_factory.mktemp('fault-backend')
    scenarios = json.loads(DEFAULT_SCENARIOS.read_text(encoding='utf-8'))
    scenarios.update(
        {
            'p3-stall': {
                'stall_after_chunks': 3,
                'stall_seconds': 0.3,
                'recover_after': 1,
                'steps': [{'content': 'abcdefghSECOND_PART'}],
            },
            'p3-partial': {
                'disconnect_after_chunks': 3,
                'recover_after': 1,
                'steps': [{'content': 'abcdefghSECOND_PART'}],
            },
            'p3-recover-429': {'status': 429, 'recover_after': 1, 'steps': [{'content': 'RECOVERED'}]},
        }
    )
    scenario_file = directory / 'scenarios.json'
    scenario_file.write_text(json.dumps(scenarios))
    state = directory / 'state.json'
    record = directory / 'requests.jsonl'
    with (directory / 'server.log').open('w') as log:
        process = subprocess.Popen(
            [
                sys.executable,
                '-m',
                'tools.runners.mock_llm',
                '--host',
                '127.0.0.1',
                '--port',
                '0',
                '--state-file',
                str(state),
                '--scenarios',
                str(scenario_file),
                '--record',
                str(record),
            ],
            cwd=root,
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 5
            while not state.exists():
                if process.poll() is not None:
                    diagnostic = (directory / 'server.log').read_text()
                    if 'PermissionError: [Errno 1] Operation not permitted' in diagnostic:
                        pytest.skip('Sandbox forbids loopback socket creation; real HTTP acceptance is unverified')
                    pytest.fail(diagnostic)
                assert time.monotonic() < deadline, 'mock backend startup timed out'
                time.sleep(0.01)
            yield SimpleNamespace(url=json.loads(state.read_text())['base_url'], record=record)
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)


async def records(backend, scope, expected):
    deadline = time.monotonic() + 2
    while True:
        # Handlers append after completing (including a configured stall).
        try:
            rows = [json.loads(line) for line in backend.record.read_text().splitlines()]
        except (FileNotFoundError, json.JSONDecodeError):
            rows = []
        rows = [row for row in rows if row['request'].get('mock_scope') == scope]
        if len(rows) >= expected:
            return rows
        assert time.monotonic() < deadline, f'missing request records for {scope}: {rows}'
        await asyncio.sleep(0.01)


def configure(backend, provider, model, name, *, timeout=1):
    provider.requester = LiteLLMRequester(
        provider.requester.ap,
        {'base_url': backend.url, 'custom_llm_provider': 'openai', 'timeout': timeout, 'num_retries': 0},
    )
    provider._record_call = AsyncMock()
    model.model_entity.name = name
    model.model_entity.extra_args = {}


def options(scope, retries, **timeouts):
    return {
        'extra_body': {'mock_scope': scope},
        'request_policy': {
            'retries': retries,
            'backoff_base': 0.001,
            'backoff_max': 0.002,
            **timeouts,
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize(
    'name,retries,attempts,success',
    [
        ('mock-recover-503', 0, 1, False),
        ('mock-recover-503', 2, 2, True),
        ('p3-recover-429', 2, 2, True),
        ('mock-429', 2, 3, False),
        ('mock-503', 2, 3, False),
    ],
)
async def test_http_faults_have_one_shared_retry_budget(
    backend, runtime_provider, runtime_llm_model, streaming, name, retries, attempts, success
):
    # The first-event deadline includes client setup. Allow the HTTP fault to reach the caller on busy CI workers.
    configure(backend, runtime_provider, runtime_llm_model, name, timeout=5)
    scope = f'{name}-{streaming}-{retries}'
    fault_status = 429 if '429' in name else 503

    async def call():
        kwargs = dict(
            query=None,
            model=runtime_llm_model,
            messages=[Message(role='user', content='hello')],
            extra_args=options(scope, retries, total_timeout=10),
            execution_context=TEST_EXECUTION_CONTEXT,
        )
        if streaming:
            return ''.join([chunk.content or '' async for chunk in runtime_provider.invoke_llm_stream(**kwargs)])
        return (await runtime_provider.invoke_llm(**kwargs)).content

    async with asyncio.timeout(15):
        if success:
            assert 'RECOVER' in await call()
        else:
            with pytest.raises(RequesterError) as caught:
                await call()
            assert caught.value.status_code == fault_status, caught.value.as_dict()
    rows = await records(backend, scope, attempts)
    assert len(rows) == attempts
    assert [row['status'] for row in rows] == ([fault_status] * attempts if not success else [fault_status, 200])
    assert all(row['response_complete'] for row in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'name,kind,position',
    [
        ('mock-stream-disconnect', 'stream_disconnect', 2),
        ('mock-recover-stream-disconnect', 'stream_disconnect', 2),
        ('p3-partial', 'stream_disconnect', 3),
        ('p3-stall', 'stream_stall', 3),
    ],
)
async def test_partial_progress_never_restarts_retry_budget(
    backend, runtime_provider, runtime_llm_model, name, kind, position
):
    configure(backend, runtime_provider, runtime_llm_model, name)
    chunks = []
    async with asyncio.timeout(4):
        with pytest.raises(RequesterError):
            async for chunk in runtime_provider.invoke_llm_stream(
                None,
                runtime_llm_model,
                [Message(role='user', content='hello')],
                extra_args=options(name, 5, total_timeout=3, stream_idle_timeout=0.1),
                execution_context=TEST_EXECUTION_CONTEXT,
            ):
                chunks.append(chunk)
    assert any(chunk.content for chunk in chunks)
    assert not any(chunk.is_final for chunk in chunks)
    rows = await records(backend, name, 1)
    assert len(rows) == 1
    assert rows[0]['faults'][0]['kind'] == kind
    if kind == 'stream_disconnect':
        assert rows[0]['faults'][0]['after_chunks'] == position
        assert rows[0]['injected_disconnect']
        assert not rows[0]['response_complete']


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [429, 503])
async def test_embedding_zero_retries_means_one_wire_attempt(
    backend, runtime_provider, runtime_embedding_model, status
):
    name = f'mock-embedding-{status}'
    configure(backend, runtime_provider, runtime_embedding_model, name)
    async with asyncio.timeout(8):
        with pytest.raises(RequesterError):
            await runtime_provider.invoke_embedding(
                runtime_embedding_model,
                ['hello'],
                extra_args={'max_retries': 0, 'num_retries': 0, 'extra_body': {'mock_scope': name}},
                execution_context=TEST_EXECUTION_CONTEXT,
            )
    rows = await records(backend, name, 1)
    assert len(rows) == 1, f'zero retry configuration produced {len(rows)} HTTP attempts'
    assert rows[0]['status'] == status


@pytest.mark.parametrize('position', [1, 2, 3])
def test_mock_disconnect_wire_framing_without_sockets(position):
    """Verify actual stream writer; HTTP client amplification still needs loopback."""
    from io import BytesIO
    from unittest.mock import Mock

    from tools.base.fake_llm import Handler, StreamDisconnected, validate_scenarios

    scenario = {'disconnect_after_chunks': position, 'steps': [{'content': 'abcdefghSECOND_PART'}]}
    validate_scenarios({'partial': scenario})
    handler = object.__new__(Handler)
    handler.wfile = BytesIO()
    handler.connection = Mock()
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    entry = {'faults': []}
    with pytest.raises(StreamDisconnected):
        handler.stream_response({}, scenario, {'content': 'abcdefghSECOND_PART'}, {'model': 'partial'}, 'stop', entry)
    wire = handler.wfile.getvalue()
    assert wire.count(b'data: ') == position
    assert b'[DONE]' not in wire
    assert not wire.endswith(b'0\r\n\r\n')
    assert entry['faults'] == [{'kind': 'stream_disconnect', 'after_chunks': position}]
    handler.connection.shutdown.assert_called_once()


def test_mock_llm_recovery_is_isolated_per_server(mock_llm):
    """Two servers using the same model and scope must see independent faults and logs."""
    import httpx

    first, second = mock_llm(), mock_llm()
    body = {'model': 'mock-recover-503', 'mock_scope': 'retry', 'messages': [{'role': 'user', 'content': 'hello'}]}
    with httpx.Client(trust_env=False) as client:
        for backend in (first, second):
            url = f'{backend.base_url}/chat/completions'
            assert client.post(url, json=body).status_code == 503
            reply = client.post(url, json=body)
            assert reply.json()['choices'][0]['message']['content'] == 'LANGBOT_RECOVERY_OK'

    for backend in (first, second):
        assert sorted((r['attempt'], r['status']) for r in backend.records(expected=2)) == [(1, 503), (2, 200)]


def test_mock_records_wait_is_bounded(mock_llm):
    server = mock_llm()
    assert server.records() == []
    with pytest.raises(TimeoutError, match='found 0'):
        server.records(expected=1, timeout=0)
    for options in ({'expected': -1}, {'timeout': float('nan')}, {'timeout': -1}):
        with pytest.raises(ValueError):
            server.records(**options)


def test_mock_recovery_counters_are_isolated_and_record_attempts(tmp_path):
    from http.server import ThreadingHTTPServer
    from unittest.mock import patch

    # Only the counter and JSONL methods are exercised; no listener is created.
    scenario = {'status': 503, 'recover_after': 1, 'steps': [{'content': 'recovered'}]}
    with patch.object(ThreadingHTTPServer, '__init__', return_value=None):
        server = MockServer(('localhost', 0), {'recovery': scenario}, tmp_path / 'attempts.jsonl')
    for scope in ('first', 'second'):
        for attempt in (1, 2):
            entry = {'path': '/v1/chat/completions'}
            controls = server.fault_controls({'model': 'recovery', 'mock_scope': scope}, scenario, entry)
            assert controls == (scenario if attempt == 1 else {})
            assert entry['attempt'] == attempt
            server.record(entry)
    rows = [json.loads(line) for line in server.record_path.read_text().splitlines()]
    assert [(row['scope'], row['attempt']) for row in rows] == [
        ('first', 1),
        ('first', 2),
        ('second', 1),
        ('second', 2),
    ]
