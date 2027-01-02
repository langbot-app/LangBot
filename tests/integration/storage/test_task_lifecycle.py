"""Scheduled file selection, dispatch and retirement share a versioned task lifetime."""
# ruff: noqa: F811

import asyncio
from types import SimpleNamespace
import uuid
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.controller.groups.schedules import SchedulesRouterGroup
from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.plugin.connector import PluginRuntimeConnector
from tests.integration.storage.test_artifact_management import _key_manager, _pins
from tests.integration.storage.artifact_helpers import (
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.integration.storage.test_plugin_artifacts import OPERATIONS, plugin_context
from tests.integration.storage.test_task_inputs import _task


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_archived_file_task_cannot_be_reenabled_by_pausing(artifact_replicas):
    case = artifact_replicas
    service = ScheduleService(case.a.app)
    owner = case.context
    key = (await case.a.app.artifact_service.create(owner, 'a', b'a'))['id']
    task = (await service.create_schedule(owner, _task(key)))['uuid']
    await service.archive_schedule(owner, task)
    assert not await _pins(case, key)
    case.a.app.schedule_service = service
    await SchedulesRouterGroup(case.a.app, case.a.client.app).initialize()
    for action in ('pause', 'resume'):
        response = await case.a.client.post(f'/api/v1/schedules/{task}/{action}', headers=case.headers)
        assert response.status_code == 400
        assert (await response.get_json())['code'] == 'invalid_input'
    with pytest.raises(ValueError, match='archived'):
        await service.update_schedule(owner, task, {'enabled': True})
    assert await service.trigger_schedule(owner, task) is None
    assert (await service.get_schedule(owner, task))['status'] == 'archived'
    assert not await _pins(case, key)


async def test_named_key_can_select_clear_and_reselect_without_claiming_another_task(artifact_replicas):
    case = artifact_replicas
    service = ScheduleService(case.a.app)
    caller, _, key_id = await _key_manager(case)
    key = (await case.a.app.artifact_service.create(caller, 'a', b'a'))['id']
    task = (await service.create_schedule(caller, _task()))['uuid']
    selected = {'action_spec': _task(key)['action_spec']}
    for _ in range(2):
        await service.update_schedule(caller, task, selected)
        assert [pin['holder_id'] for pin in await _pins(case, key)] == [task]
        await service.update_schedule(caller, task, {'action_spec': _task()['action_spec']})
        assert not await _pins(case, key)
    assert (await service.repository.get_task(caller.workspace_uuid, task)).created_by == f'schedule:api_key:{key_id}'
    legacy = await service.repository.create_task(caller.workspace_uuid, service._schedule_values(_task()))
    foreign = (await service.create_schedule(case.context, _task()))['uuid']
    for task_id in (legacy.uuid, foreign):
        with pytest.raises(PermissionError):
            await service.update_schedule(caller, task_id, selected)
    assert not await _pins(case, key)


@pytest.mark.parametrize('failure', [None, 'runtime', 'database', 'replacement'])
async def test_uninstall_retires_only_installation_dependent_tasks(artifact_replicas, failure):
    case = artifact_replicas
    service = ScheduleService(case.a.app)
    plugin = await plugin_context(case, operations=OPERATIONS | {'schedule.create'})
    key = (await case.a.app.artifact_service.create(plugin, 'a', b'a'))['id']
    task = (await service.create_schedule(plugin, _task(key)))['uuid']
    ordinary = (await service.create_schedule(plugin, _task()))['uuid']
    own = await service.upsert_self_schedule(plugin, 'daily', {'schedule_type': 'interval', 'interval_seconds': 600})
    app = case.a.app
    app.schedule_service = service
    app.scheduler_mgr = SimpleNamespace(repository=service.repository)
    connector = PluginRuntimeConnector(app, AsyncMock())
    connector.runtime_profile = 'shared'
    connector._current_execution_context = AsyncMock(return_value=case.a.context)
    connector._runtime_handler = Mock(return_value=Mock(remove_plugin_installation=AsyncMock()))
    connector._refresh_runner_registry = AsyncMock()
    notified = asyncio.Queue()
    service.repository.register_after_commit(lambda row: notified.put_nowait(row.uuid))
    installation = plugin.principal.installation_uuid
    replacement = str(uuid.uuid4())

    async def replace_installation(binding):
        async with app.persistence_mgr.tenant_uow(binding.workspace_uuid) as uow:
            await uow.execute(
                sa.update(PluginSetting)
                .where(PluginSetting.installation_uuid == installation)
                .values(installation_uuid=replacement)
            )

    if failure == 'runtime':
        connector._runtime_handler().remove_plugin_installation.side_effect = RuntimeError('runtime failed')
    elif failure == 'database':
        connector._delete_artifact_if_unreferenced = AsyncMock(side_effect=RuntimeError('database failed'))
    elif failure == 'replacement':
        connector._runtime_handler().remove_plugin_installation.side_effect = replace_installation

    if failure:
        with pytest.raises(RuntimeError):
            await connector.delete_plugin('artifact-test', 'one')
        (remaining,) = await connector._load_workspace_settings(case.a.context)
        assert remaining.installation_uuid == (replacement if failure == 'replacement' else installation)
        for task_id in (own['uuid'], task, ordinary):
            assert (await service.get_schedule(plugin, task_id))['status'] == 'active'
        assert [pin['holder_id'] for pin in await _pins(case, key)] == [task]
        assert notified.empty()
        return

    async with app.persistence_mgr.tenant_uow(case.a.context.workspace_uuid):
        await connector.delete_plugin('artifact-test', 'one')
        await asyncio.sleep(0)
        assert notified.empty()
    assert {await asyncio.wait_for(notified.get(), 5) for _ in range(2)} == {task, own['uuid']}
    assert notified.empty()
    assert not await connector._load_workspace_settings(case.a.context)
    for task_id in (own['uuid'], task):
        assert (await service.get_schedule(plugin, task_id))['archive_reason'] == 'plugin_uninstalled'
    assert (await service.get_schedule(plugin, ordinary))['status'] == 'active'
    assert not await _pins(case, key)


@pytest.mark.parametrize('operation', ['trigger', 'resume', 'update'])
async def test_concurrent_edit_invalidates_checked_definition(artifact_replicas, monkeypatch, operation):
    case = artifact_replicas
    service = ScheduleService(case.a.app)
    owner = case.context
    repo = service.repository
    # A different Agent can consume the same selection, so checking holds alone is insufficient.
    inputs = [] if operation == 'update' else [(await case.a.app.artifact_service.create(owner, 'a', b'a'))['id']]
    task = (await service.create_schedule(owner, _task(*inputs)))['uuid']
    original = repo.get_task

    async def read_before_competing_edit(workspace, task_id):
        snapshot = await original(workspace, task_id)
        await repo.update_task(workspace, task_id, action_spec_json=dict(snapshot.action_spec_json, agent_uuid='new'))
        return snapshot

    monkeypatch.setattr(repo, 'get_task', read_before_competing_edit)
    with pytest.raises(ValueError, match='changed'):
        if operation == 'update':
            await service.update_schedule(owner, task, {'interval_seconds': 600})
        else:
            await getattr(service, operation)(owner, task)
    assert (await original(owner.workspace_uuid, task)).action_spec_json['agent_uuid'] == 'new'
    assert not await service.list_runs(owner, task)
