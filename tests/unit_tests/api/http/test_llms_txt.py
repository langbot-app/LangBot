from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from langbot.pkg.api.http.controller import llms_txt
from langbot.pkg.api.http.controller import main as controller_main
from langbot.pkg.utils import constants, paths


def _app(mode: str = 'oss', api: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        deployment=SimpleNamespace(mode=mode),
        instance_config=SimpleNamespace(data={'api': api or {}}),
    )


@pytest.fixture
async def client(tmp_path, monkeypatch):
    (tmp_path / 'index.html').write_text('<html>spa</html>')
    monkeypatch.setattr(paths, 'get_frontend_path', lambda: str(tmp_path))

    async def make(ap):
        controller = controller_main.HTTPController(ap)
        await controller.register_routes()
        return controller.quart_app

    return make


async def test_served_as_plain_text_instead_of_spa(client, monkeypatch):
    monkeypatch.setattr(controller_main.group, 'preregistered_groups', [])
    app = await client(_app(api={'webhook_prefix': 'https://bot.example.com'}))
    response = await app.test_client().get('/llms.txt', headers={'Host': 'evil.example'})
    assert response.status_code == 200
    assert response.mimetype == 'text/plain'
    body = await response.get_data(as_text=True)
    assert body.startswith('# LangBot instance')
    assert constants.semantic_version in body
    assert 'Base URL: https://bot.example.com' in body
    assert '`GET https://bot.example.com/api/v1/system/info`' in body
    assert 'WS wss://bot.example.com/api/v1/runtimes/ws' in body
    assert 'POST https://bot.example.com/api/v1/runtimes/runs/{run_id}/{operation}' in body
    assert 'evil.example' not in body
    assert 'self-hosted' in body and 'global_api_key' in body


def test_cloud_variant_omits_self_hosted_bootstrap():
    body = llms_txt.render_for_app(_app('cloud', {'webui_url': 'https://cloud.langbot.app'}))
    assert 'LangBot Cloud' in body
    assert 'Base URL: https://cloud.langbot.app' in body
    assert 'global_api_key' not in body


@pytest.mark.parametrize(
    'api',
    [{}, {'webhook_prefix': 'http://127.0.0.1:5300'}, {'webui_url': 'http://localhost:3000'}, {'webui_url': 'junk'}],
)
def test_loopback_or_missing_origin_uses_relative_paths(api):
    assert llms_txt.configured_origin(SimpleNamespace(data={'api': api})) == ''
    body = llms_txt.render_for_app(_app(api=api))
    assert 'the origin you fetched this file from' in body
    assert '`GET /api/v1/system/info`' in body


def test_webui_url_wins_over_webhook_prefix():
    config = SimpleNamespace(
        data={'api': {'webui_url': 'https://ui.example.com/', 'webhook_prefix': 'https://hook.example.com'}}
    )
    assert llms_txt.configured_origin(config) == 'https://ui.example.com'


async def test_listed_endpoints_are_registered_routes(client):
    """Fail when an endpoint advertised to agents stops existing."""
    app = await client(MagicMock())
    rules = {
        ('WS' if rule.websocket else method, re.sub(r'<(?:[^:>]+:)?([^>]+)>', r'{\1}', rule.rule))
        for rule in app.url_map.iter_rules()
        for method in rule.methods
    }
    for endpoint in llms_txt.AGENT_ENDPOINTS:
        assert (endpoint.method, endpoint.path) in rules, endpoint
    from langbot.pkg.api.mcp.mount import MCPMount

    assert MCPMount.MCP_PATH_PREFIX == llms_txt.MCP_PATH
