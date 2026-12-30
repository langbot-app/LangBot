import asyncio
import io
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import server


@pytest_asyncio.fixture
async def client():
    async with TestClient(TestServer(server.application())) as client:
        async with asyncio.timeout(15):
            while (await (await client.get('/healthz')).json())['status'] != 'ok':
                await asyncio.sleep(0.05)
        yield client


async def failure(client, status, code, **fields):
    response = await client.post('/v1/render', json={'html': '<p>Hello</p>', **fields})
    assert response.status == status
    assert (await response.json())['error']['code'] == code


@pytest.mark.asyncio
async def test_pixel_budget(monkeypatch):
    monkeypatch.setenv('RENDERER_MAX_PIXELS', '40000')
    async with TestClient(TestServer(server.application())) as client:
        job = {'html': '<body style="height:100px;margin:0">', 'device_scale_factor': 2}
        assert (await client.post('/v1/render', json={**job, 'width': 100})).status == 200
        await failure(client, 413, 'too_large', **job, width=101)


@pytest.mark.asyncio
async def test_cleanup_deadline(monkeypatch):
    monkeypatch.setenv('RENDERER_CLOSE_TIMEOUT_MS', '100')
    drain = Mock()
    await asyncio.wait_for(server.close_resource(Mock(close=asyncio.Event().wait), drain), timeout=1)
    drain.assert_called_once_with('cleanup TimeoutError')


@pytest.mark.asyncio
async def test_supervisor_retries_close_and_missing_pid():
    pool = server.Pool()
    pool.browser = Mock(close=AsyncMock(side_effect=[RuntimeError(), None]))
    incomplete = Mock(
        close=AsyncMock(),
        new_browser_cdp_session=AsyncMock(return_value=Mock(send=AsyncMock(return_value={'processInfo': []}))),
    )
    session = Mock(send=AsyncMock(return_value={'processInfo': [{'type': 'browser', 'id': 1}]}), detach=AsyncMock())
    healthy = Mock(new_browser_cdp_session=AsyncMock(return_value=session))
    supervisor = asyncio.create_task(pool.supervise(Mock(launch=AsyncMock(side_effect=[incomplete, healthy]))))
    try:
        await asyncio.wait_for(pool.ready.wait(), timeout=5)
        assert pool.browser is healthy
        incomplete.close.assert_awaited_once()
    finally:
        supervisor.cancel()
        with pytest.raises(asyncio.CancelledError):
            await supervisor


@pytest.mark.asyncio
async def test_limits(client, monkeypatch):
    await failure(client, 400, 'invalid_input', width=2001)
    await failure(client, 400, 'invalid_input', device_scale_factor=4)
    await failure(client, 400, 'invalid_input', timeout_ms=30001)
    await failure(client, 413, 'too_large', html='界' * 700000)
    await failure(client, 413, 'too_large', html='<div style="height:8001px"></div>')
    assert server.MAX_IMAGE_BYTES == 10 * 1024**2
    monkeypatch.setattr(server, 'MAX_IMAGE_BYTES', 10)
    await failure(client, 413, 'too_large')
    monkeypatch.setenv('RENDERER_TOKEN', 'test-only')
    await failure(client, 401, 'unauthorized')
    assert (await client.get('/healthz')).status == 200


@pytest.mark.asyncio
async def test_resources_and_dimensions(client, monkeypatch):
    urls = ['http://127.0.0.1/pixel', 'http://169.254.169.254/pixel', 'https://example.org/pixel']
    aborted = []
    original = server.route_resource

    async def observe(route):
        await original(route)
        aborted.append(route.request.url)

    monkeypatch.setattr(server, 'route_resource', observe)
    html = '<style>*{margin:0}body{background:#008800;height:45px}</style>' + ''.join(
        f'<img src="{url}">' for url in urls
    )
    for fmt in ('jpeg', 'png'):
        response = await client.post('/v1/render', json={'html': html, 'width': 120, 'format': fmt})
        assert response.content_type == 'image/' + fmt
        image = Image.open(io.BytesIO(await response.read()))
        assert image.size == (240, 90) == tuple(int(response.headers['X-Render-' + key]) for key in ('Width', 'Height'))
        assert image.getpixel((220, 60))[1] > 120
        assert set(aborted) == set(urls)
    response = await client.post('/v1/render', json={'html': html, 'width': 101, 'device_scale_factor': 0.5})
    assert Image.open(io.BytesIO(await response.read())).width == int(response.headers['X-Render-Width']) == 51


@pytest.mark.asyncio
async def test_queue_timeout_and_recovery(client, monkeypatch):
    original = server.screenshot
    gate = asyncio.Event()

    async def held(*args):
        await gate.wait()
        return await original(*args)

    monkeypatch.setattr(server, 'screenshot', held)
    requests = [asyncio.ensure_future(client.post('/v1/render', json={'html': 'test'})) for _ in range(6)]
    async with asyncio.timeout(3):
        while (await (await client.get('/healthz')).json())['queued'] != 3:
            await asyncio.sleep(0.01)
    await failure(client, 503, 'busy')
    gate.set()
    assert all(response.status == 200 for response in await asyncio.gather(*requests))
    await failure(client, 504, 'timeout', timeout_ms=1)
    assert (await client.post('/v1/render', json={'html': 'next'})).status == 200


@pytest.mark.asyncio
async def test_slow_close_does_not_restart():
    drain = Mock()
    await server.close_resource(Mock(close=lambda: asyncio.sleep(0.5)), drain)
    drain.assert_not_called()


@pytest.mark.asyncio
async def test_keepalive_renders_when_idle_and_skips_busy(monkeypatch):
    monkeypatch.setenv('RENDERER_KEEPALIVE_SECONDS', '1')
    calls = []
    original = server.screenshot

    async def observe(browser, job, *args):
        calls.append(job.html)
        return await original(browser, job, *args)

    monkeypatch.setattr(server, 'screenshot', observe)
    async with TestClient(TestServer(server.application())) as client:
        async with asyncio.timeout(15):
            while (await (await client.get('/healthz')).json())['status'] != 'ok':
                await asyncio.sleep(0.05)
        for _ in range(4):
            assert (await client.post('/v1/render', json={'html': 'busy'})).status == 200
            await asyncio.sleep(0.5)
        assert server.KEEPALIVE_HTML not in calls
        async with asyncio.timeout(10):
            while (health := await (await client.get('/healthz')).json())['browser']['keepalive_ms'] is None:
                await asyncio.sleep(0.1)
        assert server.KEEPALIVE_HTML in calls
        assert health['status'] == 'ok' and health['totals'] == {'ok': 4, 'failed': 0}
        assert health['browser']['jobs_since_restart'] == 4
        assert isinstance(health['browser']['keepalive_ms'], int)


@pytest.mark.asyncio
async def test_keepalive_failure_restarts_browser(monkeypatch):
    monkeypatch.setenv('RENDERER_KEEPALIVE_SECONDS', '1')

    async def broken(*args):
        raise server.Error('stalled')

    async with TestClient(TestServer(server.application())) as client:
        async with asyncio.timeout(15):
            while (await (await client.get('/healthz')).json())['status'] != 'ok':
                await asyncio.sleep(0.05)
        monkeypatch.setattr(server, 'screenshot', broken)
        async with asyncio.timeout(10):
            while (await (await client.get('/healthz')).json())['browser']['restarts'] < 1:
                await asyncio.sleep(0.1)
        monkeypatch.undo()
        assert (await client.post('/v1/render', json={'html': 'after'})).status == 200
