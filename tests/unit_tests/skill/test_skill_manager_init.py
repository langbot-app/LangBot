from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.skill.manager import SkillManager


CONTEXT = ExecutionContext('instance-a', 'workspace-a', 4)


def _manager(*, binding=None, binding_error=None, skills=()):
    get_binding = AsyncMock(return_value=binding)
    if binding_error is not None:
        get_binding.side_effect = binding_error
    app = SimpleNamespace(
        workspace_service=SimpleNamespace(get_execution_binding=get_binding),
        skill_repository=SimpleNamespace(list_skills=AsyncMock(return_value=list(skills))),
        logger=SimpleNamespace(info=lambda message: None, warning=lambda message: None),
    )
    return SkillManager(app)


@pytest.mark.asyncio
async def test_initialize_without_unambiguous_binding_defers_loading():
    manager = _manager(binding_error=RuntimeError('ambiguous'))

    await manager.initialize()

    assert manager._skills_by_scope == {}
    manager.ap.skill_repository.list_skills.assert_not_awaited()


@pytest.mark.asyncio
async def test_initialize_loads_skills_for_bound_workspace():
    binding = SimpleNamespace(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=4)
    manager = _manager(
        binding=binding,
        skills=[
            {'name': 'summarize', 'display_name': 'Summarize', 'description': 'Summarize text'},
            {'name': 'broken', 'description': ''},
            {'display_name': 'unnamed'},
        ],
    )

    await manager.initialize()

    assert manager.get_skills(CONTEXT) == {
        'summarize': {'name': 'summarize', 'display_name': 'Summarize', 'description': 'Summarize text'},
        'broken': {'name': 'broken', 'description': ''},
    }
    assert manager.total_cached_skill_count() == 2
    manager.ap.skill_repository.list_skills.assert_awaited_once_with(CONTEXT)


def test_skill_context_requires_workspace_and_fenced_generation():
    manager = _manager(binding=None)

    with pytest.raises(WorkspaceRequiredError, match='Workspace context is required'):
        manager.get_skills(None)

    with pytest.raises(ValueError, match='explicit fenced execution context'):
        manager.get_skills(ExecutionContext('instance-a', 'workspace-a', 0))


@pytest.mark.asyncio
async def test_reload_skills_evicts_previous_placement_generation():
    manager = _manager(skills=[{'name': 'old'}])
    old_context = ExecutionContext('instance-a', 'workspace-a', 4)
    new_context = ExecutionContext('instance-a', 'workspace-a', 5)
    manager.ap.skill_repository.list_skills.side_effect = [[{'name': 'old'}], [{'name': 'new'}]]

    await manager.reload_skills(old_context)
    await manager.reload_skills(new_context)

    assert manager.get_skills(old_context) == {}
    assert manager.get_skills(new_context) == {'new': {'name': 'new'}}


@pytest.mark.asyncio
async def test_reload_skills_requires_repository():
    manager = _manager()
    manager.ap.skill_repository = None

    with pytest.raises(RuntimeError, match='Skill repository unavailable'):
        await manager.reload_skills(CONTEXT)


@pytest.mark.asyncio
async def test_reload_skills_propagates_repository_failure():
    manager = _manager()
    manager.ap.skill_repository.list_skills.side_effect = RuntimeError('catalog unavailable')

    with pytest.raises(RuntimeError, match='catalog unavailable'):
        await manager.reload_skills(CONTEXT)
