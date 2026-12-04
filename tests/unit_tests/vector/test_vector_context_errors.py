from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.vector.mgr import VectorDBManager
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=3,
)


def _manager(*, workspace_service=None, result=None):
    persistence = SimpleNamespace(
        execute_async=AsyncMock(return_value=result),
        tenant_uow=lambda workspace_uuid: _Uow(),
    )
    app = SimpleNamespace(
        workspace_service=workspace_service,
        persistence_mgr=persistence,
        logger=SimpleNamespace(warning=lambda message: None),
    )
    return VectorDBManager(app)


class _Uow:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.mark.parametrize(
    ('execution_context', 'knowledge_base_uuid', 'message'),
    [
        (None, 'kb-a', 'ExecutionContext is required'),
        (ExecutionContext('', 'workspace-a', 1), 'kb-a', 'Instance, Workspace'),
        (ExecutionContext('instance-a', 'workspace-a', 1), '', 'Instance, Workspace'),
        (ExecutionContext('instance-a', 'workspace-a', 0), 'kb-a', 'positive placement'),
    ],
)
def test_physical_collection_name_requires_complete_context(execution_context, knowledge_base_uuid, message):
    with pytest.raises(WorkspaceRequiredError, match=message):
        VectorDBManager.physical_collection_name(execution_context, knowledge_base_uuid)


@pytest.mark.asyncio
async def test_validate_execution_context_rejects_missing_workspace_service():
    manager = _manager(workspace_service=None)

    with pytest.raises(WorkspaceRequiredError, match='execution service is unavailable'):
        await manager._validate_execution_context(CONTEXT)


@pytest.mark.asyncio
async def test_validate_execution_context_rejects_wrong_instance_binding():
    workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(return_value=SimpleNamespace(instance_uuid='instance-b'))
    )
    manager = _manager(workspace_service=workspace_service)

    with pytest.raises(WorkspaceRequiredError, match='another LangBot instance'):
        await manager._validate_execution_context(CONTEXT)

    workspace_service.get_execution_binding.assert_awaited_once_with('workspace-a', expected_generation=3)


@pytest.mark.asyncio
async def test_resolve_physical_collection_name_rejects_missing_knowledge_base():
    workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(return_value=SimpleNamespace(instance_uuid='instance-a'))
    )
    result = SimpleNamespace(first=lambda: None)
    manager = _manager(workspace_service=workspace_service, result=result)

    with pytest.raises(WorkspaceNotFoundError, match='Knowledge base not found'):
        await manager._resolve_physical_collection_name(CONTEXT, 'kb-missing')
