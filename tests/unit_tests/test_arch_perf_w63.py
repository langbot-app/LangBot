"""Focused regression coverage for the wave 63 performance changes."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import math
from types import SimpleNamespace

import pytest

from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.service import knowledge as knowledge_service
from langbot.pkg.entity.persistence.artifact import ArtifactReference
from langbot.pkg.entity.persistence.rag import File
from langbot.pkg.plugin import connector as connector_module


class _UnitOfWork:
    def __init__(self, calls: list[object]) -> None:
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, statement):
        self.calls.append(statement)
        return SimpleNamespace(rowcount=1)


@pytest.mark.asyncio
@pytest.mark.parametrize('file_count', [0, 3, 501])
async def test_knowledge_delete_batches_chunk_and_file_deletes(monkeypatch, file_count):
    calls: list[object] = []
    image_lookups = []
    files = [SimpleNamespace(uuid=f'file-{index}', status='complete', artifact_id=None) for index in range(file_count)]

    class _Persistence:
        def tenant_uow(self, _workspace_uuid):
            return _UnitOfWork(calls)

        async def execute_async(self, statement):
            entity = statement.column_descriptions[0]['entity']
            if entity is ArtifactReference:
                image_lookups.append(statement)
                return SimpleNamespace(all=lambda: [])
            assert entity is File
            return SimpleNamespace(all=lambda: files)

    app = SimpleNamespace(
        persistence_mgr=_Persistence(),
        rag_mgr=SimpleNamespace(
            get_knowledge_base_by_uuid=lambda *_args: asyncio.sleep(0, result=None),
            delete_knowledge_base=lambda *_args: asyncio.sleep(0),
        ),
        artifact_service=SimpleNamespace(release_business=lambda *_args, **_kwargs: asyncio.sleep(0)),
    )
    service = knowledge_service.KnowledgeService(app)
    context = ExecutionContext('instance', 'workspace', 1)
    monkeypatch.setattr(service, 'get_knowledge_base', lambda *_args: asyncio.sleep(0, result={}))
    monkeypatch.setattr(knowledge_service.usage, 'inc', lambda *_args, **_kwargs: None)

    await service.delete_knowledge_base(context, 'kb')

    batches = math.ceil(file_count / 500)
    # One fence, one deleting update, bounded child batches, and one KB delete.
    assert len(image_lookups) == batches
    assert len(calls) == 3 + batches * 2
    assert sum('file_id IN' in str(statement) for statement in calls) == batches
    assert sum('uuid IN' in str(statement) for statement in calls) == batches


@pytest.mark.asyncio
async def test_list_plugins_keeps_permission_and_install_source_projection(monkeypatch):
    connector = object.__new__(connector_module.PluginRuntimeConnector)
    connector.ap = SimpleNamespace()
    connector.is_enable_plugin = True
    connector._runtime_available = lambda: True
    connector._operation_bindings = lambda: asyncio.sleep(0, result=[object()])
    connector._current_execution_context = lambda: asyncio.sleep(0, result=object())
    setting = SimpleNamespace(
        plugin_author='fixture',
        plugin_name='plugin',
        enabled=True,
        install_info={'source': 'fixture'},
        install_source='local',
        created_at=datetime.datetime(2025, 1, 1, tzinfo=datetime.UTC),
        permission_declaration=None,
        permission_snapshot={},
    )
    connector._load_workspace_settings = lambda *_args: asyncio.sleep(0, result=[setting])

    class _Runtime:
        def installation_scope(self, _binding):
            return contextlib.nullcontext()

        async def list_plugins(self):
            return [
                {
                    'manifest': {
                        'manifest': {
                            'metadata': {'author': 'fixture', 'name': 'plugin'},
                        }
                    },
                    'debug': False,
                }
            ]

    connector._runtime_handler = lambda: _Runtime()
    monkeypatch.setattr(connector_module, 'compatibility', lambda _manifest: {'status': 'compatible'})
    monkeypatch.setattr(
        'langbot.pkg.api.application.plugin_permissions.permission_status',
        lambda *_args: {'compatibility_mode': True, 'pending_confirmation': False},
    )

    result = await connector.list_plugins()

    assert result[0]['permission_status'] == {
        'compatibility_mode': True,
        'pending_confirmation': False,
    }
    assert result[0]['install_source'] == 'local'


@pytest.mark.asyncio
async def test_installed_plugin_package_uses_async_archive_inspection(monkeypatch):
    connector = object.__new__(connector_module.PluginRuntimeConnector)
    context = ExecutionContext('instance', 'workspace', 1)
    setting = SimpleNamespace(
        install_source='local',
        artifact_digest='digest',
    )
    connector._setting_for_plugin = lambda *_args: asyncio.sleep(0, result=(context, setting))
    connector._load_artifact_package = lambda *_args: asyncio.sleep(0, result=b'fixture')
    calls: list[object] = []

    async def fake_to_thread(function, *args, **kwargs):
        calls.append(function)
        return ({'metadata': {'version': '1.0.0'}}, [], [])

    monkeypatch.setattr(connector_module.asyncio, 'to_thread', fake_to_thread)

    result = await connector.get_installed_plugin_package('fixture', 'plugin')

    assert result['filename'] == 'fixture-plugin-1.0.0.lbpkg'
    assert calls == [connector_module.inspect_plugin_archive_metadata]
