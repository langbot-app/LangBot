"""Mutation guards for configuration, discovery, and plugin package boundaries."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from types import SimpleNamespace

import pytest
import httpx
import yaml

from langbot.pkg.config.impls.json import JSONConfigFile
from langbot.pkg.config.impls.yaml import YAMLConfigFile
from langbot.pkg.config.manager import ConfigManager, load_json_config, load_yaml_config
from langbot.pkg.discover import engine
from langbot.pkg.plugin.archive import (
    ArchiveCertificateState,
    inspect_plugin_archive,
    inspect_plugin_archive_metadata,
)
from langbot.pkg.plugin.connector import PluginRuntimeConnector
from langbot.pkg.plugin import marketplace_upgrade as marketplace


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('config_type', 'encode', 'factory'),
    [
        (JSONConfigFile, json.dumps, load_json_config),
        (YAMLConfigFile, yaml.safe_dump, load_yaml_config),
    ],
)
async def test_config_factories_return_loaded_manager_with_completion(
    tmp_path, config_type, encode, factory
):
    path = tmp_path / ('config.json' if config_type is JSONConfigFile else 'config.yaml')
    path.write_text(encode({'name': 'fixture'}), encoding='utf-8')

    manager = await factory(str(path), template_data={'name': 'default', 'fallback': True})

    assert isinstance(manager, ConfigManager)
    assert isinstance(manager.file, config_type)
    assert manager.data == {'name': 'fixture', 'fallback': True}


@pytest.mark.asyncio
@pytest.mark.parametrize('config_type', [JSONConfigFile, YAMLConfigFile])
async def test_config_create_requires_a_template(tmp_path, config_type):
    config = config_type(str(tmp_path / 'missing.cfg'))

    with pytest.raises(ValueError, match='template_file_name or template_data must be provided'):
        await config.create()


def _manifest(name: str, kind: str = 'Adapter') -> dict:
    return {
        'apiVersion': 'v1',
        'kind': kind,
        'metadata': {'name': name, 'label': {'en_US': name}},
        'spec': {'config': []},
    }


def test_discovery_no_save_and_depth_boundary(monkeypatch):
    resources = {
        'root.yaml': _manifest('root'),
        'components/root.yaml': _manifest('root'),
        'components/nested.yaml': _manifest('nested'),
    }
    files = {
        'components': ['root.yaml', 'nested'],
        'components/nested': ['nested.yaml'],
    }
    monkeypatch.setattr(engine.importutil, 'read_resource_file', lambda path: yaml.safe_dump(resources[path]))
    monkeypatch.setattr(engine.importutil, 'list_resource_files', lambda path: files[path])
    monkeypatch.setattr(engine.importutil, 'is_resource_dir', lambda path: path == 'components/nested')
    discovery = engine.ComponentDiscoveryEngine(SimpleNamespace(logger=SimpleNamespace(debug=lambda _msg: None)))

    unsaved = discovery.load_component_manifest('root.yaml', no_save=True)
    assert unsaved.metadata.name == 'root'
    assert discovery.get_components_by_kind('Adapter') == []

    root_only = discovery.load_component_manifests_in_dir('components', max_depth=1)
    assert [component.metadata.name for component in root_only] == ['root']
    assert [component.metadata.name for component in discovery.get_components_by_kind('Adapter')] == ['root']


def _archive(entries: dict[str, str | bytes]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return stream.getvalue()


def test_archive_inspection_reports_certificate_digest_and_legacy_tuple():
    manifest = yaml.safe_dump(
        {
            'apiVersion': 'v1',
            'kind': 'Plugin',
            'metadata': {'name': 'fixture'},
            'certification': {
                'runtime_profile': 'shared',
                'certificate': {'certificate_id': 'fixture-cert'},
            },
        }
    )
    package = _archive({'manifest.yaml': manifest, 'requirements.txt': '# ignored\nhttpx==1\n'})

    inspection = inspect_plugin_archive(package)

    assert inspection.manifest['metadata']['name'] == 'fixture'
    assert inspection.requirements == ['httpx==1']
    assert inspection.certificate.state is ArchiveCertificateState.DECLARED
    assert inspection.certificate.runtime_profile == 'shared'
    assert inspection.certificate.payload == {'certificate_id': 'fixture-cert'}
    assert inspection.artifact_digest == hashlib.sha256(package).hexdigest()
    assert inspect_plugin_archive_metadata(package) == (
        inspection.manifest,
        inspection.requirements,
        inspection.names,
    )


@pytest.mark.parametrize(
    ('certification', 'state'),
    [(None, ArchiveCertificateState.ABSENT), ('invalid', ArchiveCertificateState.MALFORMED)],
)
def test_archive_certificate_declaration_states_are_exact(certification, state):
    manifest = {'apiVersion': 'v1', 'kind': 'Plugin', 'metadata': {'name': 'fixture'}}
    if certification is not None:
        manifest['certification'] = certification
    package = _archive({'manifest.yaml': yaml.safe_dump(manifest)})

    assert inspect_plugin_archive(package).certificate.state is state


def test_archive_without_manifest_can_be_inspected_only_when_explicitly_allowed():
    package = _archive({'plugin.py': 'VALUE = 1'})

    inspection = inspect_plugin_archive(package, require_manifest=False)

    assert inspection.manifest == {}
    assert inspection.requirements == []
    assert inspection.names == ['plugin.py']
    with pytest.raises(ValueError, match='manifest.yaml is required'):
        inspect_plugin_archive(package)


def test_connector_applies_persisted_install_source_and_filters_private_info():
    setting = SimpleNamespace(
        install_source='marketplace',
        install_info={'plugin_version': '1.2.3', '_artifact': 'private'},
    )
    info = {'debug': False, 'install_source': 'runtime', 'install_info': {'stale': True}}

    PluginRuntimeConnector._apply_setting_install_source(info, setting)

    assert info == {
        'debug': False,
        'install_source': 'marketplace',
        'install_info': {'plugin_version': '1.2.3'},
    }


def test_connector_debug_and_missing_source_leave_runtime_info_unchanged():
    for setting, info in [
        (SimpleNamespace(install_source='marketplace', install_info={'x': 1}), {'debug': True, 'x': 2}),
        (SimpleNamespace(install_source='', install_info={'x': 1}), {'debug': False, 'x': 2}),
    ]:
        original = dict(info)
        PluginRuntimeConnector._apply_setting_install_source(info, setting)
        assert info == original


def test_connector_runtime_debug_port_uses_configured_port_and_default():
    connector = PluginRuntimeConnector.__new__(PluginRuntimeConnector)
    connector.ap = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={'plugin': {'display_plugin_debug_url': 'ws://example.com:5511/plugin/debug/ws'}}
        )
    )
    assert connector._managed_runtime_debug_port() == 5511

    connector.ap.instance_config.data = {'plugin': {}}
    assert connector._managed_runtime_debug_port() == 5401
    assert PluginRuntimeConnector._runtime_port_from_url('://invalid', default=9) == 9


@pytest.mark.asyncio
async def test_marketplace_version_fetch_prefers_compatible_and_skips_invalid_responses(monkeypatch):
    responses = [
        httpx.Response(200, json={'data': {'plugin': {'compatible_version': '1.2.3', 'latest_version': '9.9.9'}}}),
        httpx.Response(200, json={'data': {'plugin': {'latest_version': '2.0.0'}}}),
        httpx.Response(503, json={'data': {'plugin': {'latest_version': '3.0.0'}}}),
    ]

    class FakeClient:
        def __init__(self):
            self.calls = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            response = responses.pop(0)
            response.request = httpx.Request('GET', url)
            return response

    client = FakeClient()
    monkeypatch.setattr(marketplace.httpx, 'AsyncClient', lambda **_kwargs: client)

    result = await marketplace.fetch_latest_versions('https://space.example', ['a/plugin', 'b/plugin', 'c/plugin'])

    assert result == {'a/plugin': '1.2.3', 'b/plugin': '2.0.0'}
    assert [call[0] for call in client.calls] == [
        'https://space.example/api/v1/marketplace/plugins/a/plugin',
        'https://space.example/api/v1/marketplace/plugins/b/plugin',
        'https://space.example/api/v1/marketplace/plugins/c/plugin',
    ]
