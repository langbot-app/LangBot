from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from langbot.pkg.discover import engine
from langbot.pkg.utils import version


def test_version_comparison_respects_major_boundary_and_patch_segments():
    manager = version.VersionManager(SimpleNamespace())

    assert manager._is_newer('4.11.10', '4.11.9') is True
    assert manager._is_newer('v4.12.4', 'v4.12.3.dev0') is True
    assert manager._is_newer('5.0.0', '4.99.99') is False
    assert manager._is_newer('4.11.9', '4.11.9') is False
    assert manager._is_newer('4.11.10.1', '4.11.9.0') is True
    assert manager._is_newer('', '4.11.9') is False


@pytest.mark.parametrize(
    'release, installed',
    [
        ('v4.12.2', 'v4.12.3.dev0'),
        ('v4.11.9', 'v4.11.10'),
        ('4.9.10', '4.10.0'),
        ('4.11.9.3', '4.11.10.1'),
        ('4.11', '4.11.9'),
        ('v4.latest.0', 'v4.12.2'),
    ],
)
@pytest.mark.asyncio
async def test_startup_ignores_older_or_invalid_releases(monkeypatch, release, installed):
    manager = version.VersionManager(SimpleNamespace())
    monkeypatch.setattr(manager, 'get_current_version', lambda: installed)
    monkeypatch.setattr(manager, 'get_release_list', AsyncMock(return_value=[{'tag_name': release}]))

    assert await manager.show_version_update() is None


@pytest.mark.asyncio
async def test_version_release_lookup_fails_closed_and_reports_new_release(monkeypatch):
    app = SimpleNamespace(proxy_mgr=SimpleNamespace(get_forward_proxies=Mock(return_value={})), logger=Mock())
    manager = version.VersionManager(app)
    response = Mock()
    response.raise_for_status = Mock()
    monkeypatch.setattr(version.requests, 'get', Mock(return_value=response))
    monkeypatch.setattr(
        version.httpclient, 'parse_json_response', _async_return({'code': 0, 'data': [{'tag_name': '4.12.0'}]})
    )
    monkeypatch.setattr(manager, 'get_current_version', lambda: '4.11.9')

    assert await manager.get_release_list() == [{'tag_name': '4.12.0'}]
    assert await manager.is_new_version_available() is True
    assert (await manager.show_version_update())[1] == version.logging.INFO

    monkeypatch.setattr(version.requests, 'get', Mock(side_effect=RuntimeError('offline')))
    assert await manager.get_release_list() == []
    assert await manager.is_new_version_available() is False
    assert await manager.show_version_update() is None


@pytest.mark.asyncio
async def test_version_handles_unexpected_payload_and_reports_check_errors(monkeypatch):
    app = SimpleNamespace(proxy_mgr=SimpleNamespace(get_forward_proxies=Mock(return_value={})), logger=Mock())
    manager = version.VersionManager(app)
    response = Mock()
    response.raise_for_status = Mock()
    monkeypatch.setattr(version.requests, 'get', Mock(return_value=response))
    monkeypatch.setattr(version.httpclient, 'parse_json_response', _async_return({'code': 1, 'msg': 'bad payload'}))

    assert await manager.get_release_list() == []
    app.logger.warning.assert_called_once()

    manager.is_new_version_available = AsyncMock(side_effect=RuntimeError('check failed'))
    message, level = await manager.show_version_update()
    assert 'check failed' in message
    assert level == version.logging.WARNING


def _async_return(value):
    async def inner(*_args, **_kwargs):
        return value

    return inner


def test_discovery_loads_manifest_defaults_and_rejects_invalid_manifest(monkeypatch):
    app = SimpleNamespace(logger=Mock())
    discovery = engine.ComponentDiscoveryEngine(app)
    manifest = {
        'apiVersion': 'v1',
        'kind': 'Adapter',
        'metadata': {'name': 'demo', 'label': {'en_US': 'Demo'}},
        'spec': {'config': []},
        'execution': {'python': {'path': './adapter.py', 'attr': 'Adapter'}},
    }
    monkeypatch.setattr(engine.importutil, 'read_resource_file', lambda _path: yaml.safe_dump(manifest))

    component = discovery.load_component_manifest('demo.yaml')

    assert component.metadata.description.en_US == ''
    assert component.metadata.icon == ''
    assert component.execution.python.path == 'adapter.py'
    assert component.icon_rel_path is None
    assert discovery.get_components_by_kind('Adapter') == [component]

    monkeypatch.setattr(engine.importutil, 'read_resource_file', lambda _path: 'kind: invalid')
    assert discovery.load_component_manifest('invalid.yaml') is None


def test_component_helpers_find_components_and_import_python_class(monkeypatch):
    manifest = {
        'apiVersion': 'v1',
        'kind': 'Adapter',
        'metadata': {'name': 'demo', 'label': {'en_US': 'Demo'}, 'icon': 'icon.png'},
        'spec': {'config': []},
        'execution': {'python': {'path': './adapter.py', 'attr': 'Adapter'}},
    }
    component = engine.Component('builtin', manifest, 'sources/demo.yaml')
    fake_module = SimpleNamespace(Adapter=object)
    imported = Mock(return_value=fake_module)
    monkeypatch.setattr(engine.importlib, 'import_module', imported)

    assert component.icon_rel_path == 'sources/icon.png'
    assert component.to_plain_dict()['name'] == 'demo'
    assert component.get_python_component_class() is object
    imported.assert_called_once_with('langbot.sources.adapter')


def test_discover_blueprint_walks_real_resource_groups_and_validates_kind(monkeypatch):
    app = SimpleNamespace(logger=Mock())
    discovery = engine.ComponentDiscoveryEngine(app)

    def component(kind, name):
        return {
            'apiVersion': 'v1',
            'kind': kind,
            'metadata': {'name': name, 'label': {'en_US': name}},
            'spec': {'config': []},
        }

    resources = {
        'blueprint.yaml': {
            'apiVersion': 'v1',
            'kind': 'Blueprint',
            'metadata': {'name': 'blueprint', 'label': {'en_US': 'Blueprint'}},
            'spec': {
                'components': {
                    'ComponentTemplate': {'fromFiles': ['template.yaml']},
                    'Adapter': {'fromDirs': [{'path': 'adapters', 'maxDepth': 2}]},
                }
            },
        },
        'template.yaml': component('ComponentTemplate', 'template'),
        'adapters/root.yaml': component('Adapter', 'root'),
        'adapters/nested/child.yml': component('Adapter', 'child'),
        'invalid.yaml': {'kind': 'invalid'},
        'wrong-kind.yaml': component('Adapter', 'wrong-kind'),
    }
    files = {
        'adapters': ['root.yaml', 'nested', 'README.txt'],
        'adapters/nested': ['child.yml', 'deeper'],
    }
    dirs = {'adapters', 'adapters/nested', 'adapters/nested/deeper'}
    monkeypatch.setattr(engine.importutil, 'read_resource_file', lambda path: yaml.safe_dump(resources[path]))
    monkeypatch.setattr(engine.importutil, 'list_resource_files', lambda path: files[path])
    monkeypatch.setattr(engine.importutil, 'is_resource_dir', lambda path: path in dirs)

    manifest, groups = discovery.discover_blueprint('blueprint.yaml')

    assert manifest.kind == 'Blueprint'
    assert [item.metadata.name for item in groups['ComponentTemplate']] == ['template']
    assert [item.metadata.name for item in groups['Adapter']] == ['root', 'child']
    assert [item.metadata.name for item in discovery.get_components_by_kind('Adapter')] == ['root', 'child']
    assert discovery.get_components_by_kind('Missing') == []
    assert discovery.find_components('Adapter', groups['Adapter']) == groups['Adapter']

    with pytest.raises(ValueError, match='Invalid blueprint manifest'):
        discovery.discover_blueprint('invalid.yaml')
    with pytest.raises(AssertionError, match='Kind'):
        discovery.discover_blueprint('wrong-kind.yaml')
