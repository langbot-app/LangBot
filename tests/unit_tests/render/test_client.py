from types import SimpleNamespace

import httpx
import pytest

from langbot.pkg.render import client
from langbot.pkg.utils.outbound_url import UnsafeOutboundUrlError


def app(mode):
    return SimpleNamespace(deployment=SimpleNamespace(mode=mode), instance_config=SimpleNamespace(data={}))


@pytest.mark.parametrize(
    ('space', 'expected'),
    [
        ({}, 'https://api.langbot.cloud/v1/tools/render'),
        ({'models_gateway_api_url': 'https://models.example/api/v2/'}, 'https://models.example/api/v2/tools/render'),
    ],
)
async def test_cloud_does_not_use_instance_on_payment_required(monkeypatch, space, expected):
    monkeypatch.setenv('RENDER__URL', 'http://langbot_renderer:8000')
    cloud = app('cloud')
    cloud.instance_config.data['space'] = space
    endpoint = client.select_endpoint(cloud, {}, 'test-key')
    calls = []

    def gateway(request):
        calls.append(str(request.url))
        assert request.headers['Authorization'] == 'Bearer test-key'
        return httpx.Response(402)

    make_client = httpx.AsyncClient
    monkeypatch.setattr(
        client.httpx, 'AsyncClient', lambda **kw: make_client(transport=httpx.MockTransport(gateway), **kw)
    )
    with pytest.raises(client.RenderError) as error:
        await client.request(endpoint, '<p>test</p>', 800, 'png')
    assert error.value.status == 402
    assert calls == [expected]


@pytest.mark.parametrize('probe', [False, True])
async def test_cloud_checks_custom_destination_before_request(probe):
    endpoint = client.select_endpoint(app('cloud'), {'provider': 'custom', 'url': 'http://127.0.0.1'}, '')
    with pytest.raises(UnsafeOutboundUrlError):
        await client.request(endpoint, 'ok', 800, 'png', probe=probe)


def test_self_hosted_selection(monkeypatch):
    monkeypatch.setenv('RENDER__URL', 'http://langbot_renderer:8000')
    assert client.select_endpoint(app('oss'), {}, 'key').url == 'http://langbot_renderer:8000'
    assert client.select_endpoint(app('oss'), {'provider': 'space'}, 'key').space
    with pytest.raises(client.RenderError):
        client.select_endpoint(app('oss'), {'provider': 'off'}, 'key')
