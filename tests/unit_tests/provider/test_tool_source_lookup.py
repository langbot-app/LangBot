"""Regression tests for ToolManager.get_tool_by_source workspace binding and sandbox gating."""

from __future__ import annotations

import contextvars
import logging
from types import SimpleNamespace

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.plugin.connector import WorkspaceNotFoundError
from langbot.pkg.provider.tools.loaders.native import NativeToolLoader
from langbot.pkg.provider.tools.loaders.plugin import PluginToolLoader
from langbot.pkg.provider.tools.toolmgr import ToolManager


WORKSPACE_A = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)
WORKSPACE_B = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-b',
    placement_generation=2,
)


def _plugin_manifest(owner: str, name: str, description: str) -> SimpleNamespace:
    return SimpleNamespace(
        owner=owner,
        metadata=SimpleNamespace(
            name=name,
            description=SimpleNamespace(en_US=description),
        ),
        spec={
            'llm_prompt': description,
            'parameters': {
                'type': 'object',
                'properties': {'query': {'type': 'string'}},
            },
        },
    )


class _ScopedPluginConnector:
    """Minimal Cloud-style connector mirroring _execution_context ContextVar rules."""

    def __init__(self, catalogs_by_workspace: dict[str, list[SimpleNamespace]]) -> None:
        self._catalogs = catalogs_by_workspace
        self._execution_context: contextvars.ContextVar[ExecutionContext | None] = contextvars.ContextVar(
            'test_tool_source_lookup_ctx',
            default=None,
        )
        self.bound_workspaces: list[str] = []
        self.list_calls: list[tuple[str, list[str] | None]] = []

    async def require_workspace_context(self, context: ExecutionContext) -> ExecutionContext:
        self._execution_context.set(context)
        self.bound_workspaces.append(context.workspace_uuid)
        return context

    async def list_tools(self, bound_plugins: list[str] | None = None) -> list[SimpleNamespace]:
        current = self._execution_context.get()
        if current is None:
            raise WorkspaceNotFoundError('Plugin resource not found')
        self.list_calls.append((current.workspace_uuid, bound_plugins))
        tools = self._catalogs.get(current.workspace_uuid, [])
        if bound_plugins is None:
            return list(tools)
        allowed = set(bound_plugins)
        return [tool for tool in tools if tool.owner in allowed]


class _SandboxGate:
    def __init__(self, *, workspace_available: bool) -> None:
        self.available = True
        self.workspace_available = workspace_available
        self.checked_workspaces: list[str] = []

    async def get_backend_status(self) -> dict:
        return {'backend': {'name': 'docker', 'available': True}}

    async def is_workspace_sandbox_available(self, context: ExecutionContext) -> bool:
        self.checked_workspaces.append(context.workspace_uuid)
        return self.workspace_available


async def _make_manager(
    *,
    catalogs: dict[str, list[SimpleNamespace]] | None = None,
    sandbox_available: bool = True,
) -> tuple[ToolManager, _ScopedPluginConnector, _SandboxGate]:
    connector = _ScopedPluginConnector(catalogs or {})
    box_service = _SandboxGate(workspace_available=sandbox_available)
    ap = SimpleNamespace(
        logger=logging.getLogger('test.tool_source_lookup'),
        plugin_connector=connector,
        box_service=box_service,
    )
    manager = ToolManager(ap)
    manager.plugin_tool_loader = PluginToolLoader(ap)
    manager.native_tool_loader = NativeToolLoader(ap)
    await manager.native_tool_loader.initialize()
    return manager, connector, box_service


@pytest.mark.asyncio
async def test_plugin_source_lookup_binds_workspace_in_fresh_task():
    manager, connector, _ = await _make_manager(
        catalogs={
            WORKSPACE_A.workspace_uuid: [
                _plugin_manifest('author/search', 'lookup', 'Search Workspace A'),
            ],
        }
    )
    source_ref = {'source': 'plugin', 'source_id': 'author/search'}

    detail = await manager.get_tool_detail(WORKSPACE_A, 'lookup', source_ref=source_ref)
    description, parameters = await manager.get_tool_schema(WORKSPACE_A, 'lookup', source_ref=source_ref)

    assert detail == {
        'name': 'lookup',
        'description': 'Search Workspace A',
        'human_desc': 'Search Workspace A',
        'parameters': {
            'type': 'object',
            'properties': {'query': {'type': 'string'}},
        },
    }
    assert description == 'Search Workspace A'
    assert parameters == {'type': 'object', 'properties': {'query': {'type': 'string'}}}
    assert connector.bound_workspaces == ['workspace-a', 'workspace-a']


@pytest.mark.asyncio
async def test_plugin_source_lookup_switches_bound_workspace_instead_of_leaking_prior_tenant():
    manager, connector, _ = await _make_manager(
        catalogs={
            WORKSPACE_A.workspace_uuid: [
                _plugin_manifest('author/shared', 'lookup', 'Workspace A secret description'),
            ],
            WORKSPACE_B.workspace_uuid: [
                _plugin_manifest('author/shared', 'lookup', 'Workspace B description'),
            ],
        }
    )
    source_ref = {'source': 'plugin', 'source_id': 'author/shared'}

    await connector.require_workspace_context(WORKSPACE_A)
    detail = await manager.get_tool_detail(WORKSPACE_B, 'lookup', source_ref=source_ref)

    assert detail is not None
    assert detail['description'] == 'Workspace B description'
    assert connector.list_calls == [('workspace-b', ['author/shared'])]


@pytest.mark.asyncio
async def test_plugin_source_lookup_without_source_id_fails_closed_before_binding():
    manager, connector, _ = await _make_manager(
        catalogs={
            WORKSPACE_A.workspace_uuid: [
                _plugin_manifest('author/search', 'lookup', 'Search Workspace A'),
            ],
        }
    )

    detail = await manager.get_tool_detail(WORKSPACE_A, 'lookup', source_ref={'source': 'plugin', 'source_id': None})

    assert detail is None
    assert connector.bound_workspaces == []
    assert connector.list_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['native', 'builtin'])
async def test_native_source_lookup_honors_workspace_sandbox_availability(source):
    manager, _, box_service = await _make_manager(sandbox_available=False)
    source_ref = {'source': source, 'source_id': None}

    assert await manager.get_tool_detail(WORKSPACE_A, 'read', source_ref=source_ref) is None
    assert await manager.get_tool_schema(WORKSPACE_A, 'read', source_ref=source_ref) == (None, None)

    box_service.workspace_available = True

    detail = await manager.get_tool_detail(WORKSPACE_A, 'read', source_ref=source_ref)
    description, parameters = await manager.get_tool_schema(WORKSPACE_A, 'read', source_ref=source_ref)

    assert detail is not None and detail['name'] == 'read'
    assert isinstance(description, str) and description
    assert isinstance(parameters, dict) and 'properties' in parameters
