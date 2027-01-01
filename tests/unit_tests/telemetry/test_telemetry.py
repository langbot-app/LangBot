"""Telemetry delivery through an actual HTTP client, without external traffic."""

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from langbot.pkg.telemetry.telemetry import TelemetryManager


pytestmark = pytest.mark.asyncio
URL = 'https://space.invalid'
LOGGER = logging.getLogger(__name__)


@pytest.fixture
async def reporter(monkeypatch):
    monkeypatch.delenv('LANGBOT_TELEMETRY_INGEST_TOKEN', raising=False)
    app = SimpleNamespace(logger=LOGGER, instance_config=SimpleNamespace(data={'space': {'url': URL}}))
    service = TelemetryManager(app)
    requests = []
    replies = []

    async def deliver(transport, request):
        requests.append(request)
        result = replies.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', deliver)
    try:
        yield service, app, requests, replies
    finally:
        await service.shutdown()


@pytest.mark.parametrize(
    'config', [None, {}, {'space': {'url': ''}}, {'space': {'url': URL, 'disable_telemetry': True}}]
)
async def test_inactive_space_sends_nothing(reporter, config):
    manager, app, requests, _ = reporter
    if config is not None:
        app.instance_config.data = config
        await manager.initialize()
    assert not await manager.send({'event_type': 'instance_heartbeat'})
    assert not requests


@pytest.mark.parametrize('managed', [False, True], ids=['workspace', 'managed'])
async def test_batch_reaches_the_configured_space_with_one_reporter(reporter, monkeypatch, managed):
    manager, app, requests, replies = reporter

    async def owner(workspace):
        if workspace == 'w1':
            return SimpleNamespace(user='owner@example.invalid', space_access_token='expired')

    async def token(email):
        if email == 'owner@example.invalid':
            return 'refreshed'

    app.user_service = SimpleNamespace(get_workspace_owner=owner)
    app.space_service = SimpleNamespace(get_valid_access_token=token)
    if managed:
        app.instance_config.data['space']['url'] += '/'
        monkeypatch.setenv('LANGBOT_TELEMETRY_INGEST_TOKEN', 'managed-test')
    await manager.initialize()
    record = {
        'query_id': 'first',
        'adapter': 'gewechat',
        'runner': 'local-agent',
        'model_name': 'test',
        'version': 'v1',
    }
    payload = {'workspace_uuid': 'w1', 'records': [record, 'bad record', {'query_id': 'second'}]}
    replies.append(httpx.Response(200, json={'code': 0, 'data': {'stored': 2, 'rejected': 0}}))

    assert await manager.send(payload) is True
    (request,) = requests
    assert (request.method, str(request.url)) == ('POST', URL + '/api/v1/telemetry')
    assert json.loads(request.content) == {'workspace_uuid': 'w1', 'records': [record, {'query_id': 'second'}]}
    assert len(payload['records']) == 3
    assert request.headers.get('authorization') == (None if managed else 'Bearer refreshed')
    assert request.headers.get('x-langbot-telemetry-token') == ('managed-test' if managed else None)


async def test_partial_batch_is_not_acknowledged(reporter):
    manager, _, requests, replies = reporter
    await manager.initialize()
    replies.append(httpx.Response(200, json={'code': 0, 'data': {'stored': 1, 'rejected': 0}}))
    assert await manager.send({'records': [{'query_id': 'one'}, {'query_id': 'two'}]}) is False
    assert len(requests) == 1


@pytest.mark.parametrize('failure', ['http', 'application', 'timeout', 'offline'])
async def test_failed_delivery_is_retryable_and_does_not_poison_next_send(reporter, failure, caplog):
    manager, _, requests, replies = reporter
    await manager.initialize()
    errors = {
        'http': httpx.Response(500, json={'code': 0}),
        'application': httpx.Response(200, json={'code': 400}),
        'timeout': asyncio.TimeoutError(),
        'offline': httpx.ConnectError('offline'),
    }
    replies.extend([errors[failure], httpx.Response(200, json={'code': 0})])
    payload = {'event_type': 'instance_heartbeat', 'query_id': 'original', 'adapter': 'test'}
    with caplog.at_level(logging.DEBUG, logger=LOGGER.name):
        assert not await manager.send(payload)
    assert any(r.name == LOGGER.name and r.levelno == logging.DEBUG for r in caplog.records)
    assert not [r for r in caplog.records if r.name == LOGGER.name and r.levelno >= logging.WARNING]
    assert await manager.send(payload) is True
    assert [json.loads(req.content) for req in requests] == [payload, payload]
    assert all(
        'authorization' not in req.headers and 'x-langbot-telemetry-token' not in req.headers for req in requests
    )


async def test_logging_failure_does_not_interrupt_the_caller(reporter):
    manager, app, requests, replies = reporter
    await manager.initialize()

    def fail(*args, **kwargs):
        raise RuntimeError('logger offline')

    app.logger = SimpleNamespace(debug=fail)
    replies.append(httpx.ConnectError('offline'))
    assert not await manager.send({'event_type': 'instance_heartbeat'})
    assert len(requests) == 1
