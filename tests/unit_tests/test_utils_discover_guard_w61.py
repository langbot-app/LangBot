"""Sharp boundary guards for utilities, discovery, and configuration loading."""

from __future__ import annotations

import base64
import os
from types import SimpleNamespace

import pytest
from PIL import Image

from langbot.pkg.config.manager import ConfigManager
from langbot.pkg.discover import engine
from langbot.pkg.utils import image, importutil, outbound_url, proxy, version


def test_normalize_image_data_url_detects_real_mime_and_preserves_existing_urls():
    from io import BytesIO

    buffer = BytesIO()
    picture = Image.new("RGB", (1, 1), color="red")
    picture.save(buffer, format="PNG")
    picture.close()
    encoded = base64.b64encode(buffer.getvalue()).decode()

    assert image.normalize_image_data_url(encoded).startswith("data:image/png;base64,")
    existing = "data:image/custom;base64,fixture"
    assert image.normalize_image_data_url(existing) == existing

    with pytest.raises(ValueError, match="Invalid base64 image"):
        image.normalize_image_data_url("bm90LWltYWdl")


@pytest.mark.asyncio
async def test_bounded_image_decode_rejects_payload_over_exact_limit():
    value = base64.b64encode(b"1234").decode()
    assert await image.decode_base64_limited(value, max_bytes=4) == b"1234"
    with pytest.raises(ValueError, match="3-byte limit"):
        await image.decode_base64_limited(value, max_bytes=3)


def test_version_fourth_segment_compares_first_three_segments_only():
    manager = version.VersionManager(SimpleNamespace())

    assert manager._is_newer("4.11.10.1", "4.11.10.0") is False
    assert manager._is_newer("4.11.11.0", "4.11.10.9") is True
    assert manager._is_newer("5.0.0.0", "4.99.99.9") is False


def test_outbound_url_accepts_literal_public_ip_and_normalizes_domain_boundary(monkeypatch):
    assert outbound_url.assert_safe_outbound_url("https://93.184.216.34/fixture") == (
        "https://93.184.216.34/fixture"
    )
    monkeypatch.setattr(
        outbound_url.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(2, 1, 6, "", ("93.184.216.34", 443))],
    )
    url = "https://api.example.com./fixture"
    assert outbound_url.assert_safe_outbound_url(url, allowed_domains=("example.com",)) == url


def test_importutil_resource_directory_boundary():
    assert importutil.is_resource_dir("templates") is True
    assert importutil.is_resource_dir("templates/missing-fixture") is False


@pytest.mark.asyncio
async def test_proxy_manager_prefers_uppercase_environment_and_explicit_config(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://upper.example.com")
    monkeypatch.setenv("http_proxy", "http://lower.example.com")
    monkeypatch.setenv("HTTPS_PROXY", "https://upper.example.com")
    monkeypatch.setenv("https_proxy", "https://lower.example.com")
    app = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={"proxy": {"http": "http://config.example.com", "https": ""}}
        )
    )

    manager = proxy.ProxyManager(app)
    await manager.initialize()

    assert manager.get_forward_proxies() == {
        "http://": "http://config.example.com",
        "https://": "https://upper.example.com",
    }
    assert os.environ["HTTP_PROXY"] == "http://config.example.com"
    assert os.environ["HTTPS_PROXY"] == "https://upper.example.com"


def test_discovery_no_save_is_non_mutating_and_manifest_load_is_stored_by_default(monkeypatch):
    app = SimpleNamespace(logger=SimpleNamespace(debug=lambda *_args, **_kwargs: None))
    discovery = engine.ComponentDiscoveryEngine(app)
    manifest = {
        "apiVersion": "v1",
        "kind": "Fixture",
        "metadata": {"name": "fixture", "label": {"en_US": "Fixture"}},
        "spec": {"support_type": ["llm"]},
    }
    monkeypatch.setattr(engine.importutil, "read_resource_file", lambda _path: "\n".join([
        "apiVersion: v1",
        "kind: Fixture",
        "metadata:",
        "  name: fixture",
        "  label:",
        "    en_US: Fixture",
        "spec:",
        "  support_type:",
        "    - llm",
    ]))

    detached = discovery.load_component_manifest("fixture.yaml", no_save=True)
    assert detached.metadata.name == manifest["metadata"]["name"]
    assert discovery.get_components_by_kind("Fixture") == []

    stored = discovery.load_component_manifest("fixture.yaml")
    assert discovery.get_components_by_kind("Fixture") == [stored]


class _ConfigFile:
    def __init__(self):
        self.loaded_completion = None
        self.saved = None
        self.saved_sync = None

    async def load(self, completion=True):
        self.loaded_completion = completion
        return {"loaded": completion}

    async def save(self, data):
        self.saved = data

    def save_sync(self, data):
        self.saved_sync = data


@pytest.mark.asyncio
async def test_config_manager_forwards_completion_and_uses_current_data_for_both_saves():
    config_file = _ConfigFile()
    manager = ConfigManager(config_file)

    await manager.load_config(completion=False)
    assert config_file.loaded_completion is False
    assert manager.data == {"loaded": False}

    manager.data = {"fixture": "value"}
    await manager.dump_config()
    manager.dump_config_sync()
    assert config_file.saved == {"fixture": "value"}
    assert config_file.saved_sync == {"fixture": "value"}
