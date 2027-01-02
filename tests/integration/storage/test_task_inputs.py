"""Task ownership is independent of both the submitting run and the eventual reader."""
# ruff: noqa: F811

from dataclasses import replace
import datetime as dt
import uuid

import pytest
import sqlalchemy as sa

from langbot.pkg.agent.runner.run_inputs import InputBindingDenied, InputGrant, RunInputs
from langbot.pkg.agent.schedule_executor import AgentScheduledExecutor
from langbot.pkg.api.authz import PermissionDeniedError
from langbot.pkg.api.http.service.schedule import ScheduleService
from langbot.pkg.entity.persistence.apikey import ApiKey
from langbot.pkg.entity.persistence.workspace import WorkspaceMembership
from langbot.pkg.schedule.schemas import AgentActionSpec
from langbot.pkg.schedule.spi import ScheduledExecutionContext
from langbot.pkg.storage.artifact_references import InputHold
from langbot.pkg.storage.artifacts import ArtifactError
from tests.integration.storage.test_artifact_management import _key_manager, _pins
from tests.integration.storage.test_artifact_run_outputs import _create, _end_run, _start_run
from tests.integration.storage.artifact_helpers import (
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _task(*ids):
    return {
        'name': 'File report',
        'schedule_type': 'interval',
        'interval_seconds': 86400,
        'timezone': 'UTC',
        'action_spec': {
            'type': 'agent',
            'agent_uuid': 'report',
            'prompt_template': 'Summarize',
            'artifact_ids': list(ids),
        },
    }


async def _dispatch(case, service, task):
    row = await service.repository.get_task(case.context.workspace_uuid, task)
    context = ScheduledExecutionContext(
        row.workspace_uuid,
        task,
        str(uuid.uuid4()),
        'once',
        'retry',
        dt.datetime.now(dt.timezone.utc),
        action_type='agent',
        agent_creator=row.created_by,
        action_spec=row.action_spec_json,
    )
    runner = AgentScheduledExecutor(case.a.app)
    event = runner._event(context, AgentActionSpec.model_validate(row.action_spec_json))
    binding = runner._binding({'runner_id': 'test'}, 'report')
    plugin = await runner._pin_plugin_tools(context, binding)
    grant = await runner._input_grant(case.a.context, context, event, plugin)
    assert grant.hold == InputHold.task(task)
    assert grant.required == {'schedule.create'}
    assert [f.ref for f in event.input.attachments] == row.action_spec_json['artifact_ids']
    assert all(not (f.url or f.content or f.path) for f in event.input.attachments)
    return grant


async def test_selection_is_atomic_private_and_bound_only_until_released(artifact_replicas):
    case = artifact_replicas
    service = ScheduleService(case.a.app)
    files = case.a.app.artifact_service
    owner = case.context
    foreign, _, _ = await _key_manager(case)
    a, b = [(await files.create(owner, name, name.encode(), 'text/plain'))['id'] for name in ('a', 'b')]
    hidden = (await files.create(foreign, 'foreign', b'private', 'text/plain'))['id']
    with pytest.raises(FileNotFoundError):
        await service.create_schedule(owner, _task(a, hidden))
    assert not await service.list_schedules(owner)
    assert not await _pins(case, a)
    task = (await service.create_schedule(owner, _task(a)))['uuid']
    assert [(p['holder_type'], p['holder_id']) for p in await _pins(case, a)] == [('task_input', task)]
    assert not (await service.get_schedule(foreign, task))['action_spec']['artifact_ids']
    with pytest.raises(PermissionError):
        await service.update_schedule(foreign, task, {'name': 'changed'})
    with pytest.raises(PermissionError):
        await service.trigger_schedule(foreign, task)
    with pytest.raises(FileNotFoundError):
        await service.update_schedule(owner, task, {'action_spec': _task(b, hidden)['action_spec']})
    assert (await service.get_schedule(owner, task))['action_spec']['artifact_ids'] == [a]
    assert not await _pins(case, b)
    grant = await _dispatch(case, service, task)
    run = await _start_run(case)
    await service.update_schedule(owner, task, {'action_spec': _task(b)['action_spec']})
    assert not await _pins(case, a)
    with pytest.raises(InputBindingDenied) as denied:
        await files.bind_run_inputs(grant.sender, run, [a], hold=grant.hold, required=grant.required)
    assert isinstance(denied.value.__cause__, PermissionDeniedError)
    await service.pause_schedule(owner, task)
    assert len(await _pins(case, b)) == 1
    await service.resume_schedule(owner, task)
    grant = await _dispatch(case, service, task)
    await files.bind_run_inputs(grant.sender, run, [b], hold=grant.hold, required=grant.required)
    await service.delete_schedule(owner, task)
    assert [p['holder_type'] for p in await _pins(case, b)] == ['run_input']
    assert (await files.read_bound_run_inputs(run, [b]))[b]['content'] == b'b'
    await files.release_run_inputs(run)
    assert not await _pins(case, b)
    assert (await files.get(owner, b))['expires_at']


async def test_published_parent_output_survives_until_last_task_and_rechecks_account(artifact_replicas):
    case = artifact_replicas
    service = ScheduleService(case.a.app)
    files, owner = case.a.app.artifact_service, case.context
    parent = await _start_run(case)
    output, draft = [(await _create(case, parent, name))['id'] for name in ('sales.csv', 'draft.csv')]
    with pytest.raises(FileNotFoundError):
        await service.create_schedule(owner, _task(draft))
    await files.commit_run_outputs(parent, [output], manager_context=owner)
    children = [(await service.create_schedule(owner, _task(output)))['uuid'] for _ in range(2)]
    await files.release(owner, output)
    await _end_run(case, parent)
    await service.archive_schedule(owner, children[0])
    assert [p['holder_id'] for p in await _pins(case, output)] == [children[1]]
    grant = await _dispatch(case, service, children[1])
    child = await _start_run(case)
    async with case.a.app.persistence_mgr.tenant_uow(owner.workspace_uuid) as uow:
        await uow.execute(
            sa.update(WorkspaceMembership)
            .where(
                WorkspaceMembership.account_uuid == owner.account_uuid,
            )
            .values(role='viewer')
        )
    with pytest.raises(InputBindingDenied) as denied:
        await files.bind_run_inputs(grant.sender, child, [output], hold=grant.hold, required=grant.required)
    assert isinstance(denied.value.__cause__, PermissionDeniedError)
    with pytest.raises(InputBindingDenied) as denied:
        await _dispatch(case, service, children[1])
    assert isinstance(denied.value.__cause__, PermissionDeniedError)
    assert [p['holder_type'] for p in await _pins(case, output)] == ['task_input']


async def test_api_key_cannot_imply_member_or_bind_after_revocation(artifact_replicas):
    case = artifact_replicas
    service = ScheduleService(case.a.app)
    files = case.a.app.artifact_service
    key, _, key_id = await _key_manager(case)
    artifact = (await files.create(key, 'key.txt', b'sample', 'text/plain'))['id']
    for invalid in ('global-oss-api-key', 'legacy-oss-api-key'):
        with pytest.raises(PermissionError):
            await service.create_schedule(
                replace(key, principal=replace(key.principal, api_key_uuid=invalid)), _task(artifact)
            )
    task = (await service.create_schedule(key, _task(artifact)))['uuid']
    row = await service.repository.get_task(key.workspace_uuid, task)
    assert row.created_by == f'schedule:api_key:{key_id}'
    grant = await _dispatch(case, service, task)
    assert grant.sender.principal.api_key_uuid == key_id
    run = await _start_run(case)
    async with case.a.app.persistence_mgr.tenant_uow(key.workspace_uuid) as uow:
        await uow.execute(sa.update(ApiKey).where(ApiKey.uuid == key_id).values(status='revoked'))
    with pytest.raises(InputBindingDenied) as denied:
        await files.bind_run_inputs(grant.sender, run, [artifact], hold=grant.hold, required=grant.required)
    assert isinstance(denied.value.__cause__, ArtifactError)
    with pytest.raises(InputBindingDenied) as denied:
        await _dispatch(case, service, task)
    assert isinstance(denied.value.__cause__, ArtifactError)
    await service.archive_schedule(case.context, task)
    assert not await _pins(case, artifact)


async def test_plugin_grants_rechecked_and_uninstall_releases_only_its_holds(artifact_replicas):
    from langbot.pkg.api.context import PrincipalContext, PrincipalType
    from langbot.pkg.entity.persistence.plugin import PluginSetting
    from tests.integration.storage.test_plugin_artifacts import OPERATIONS, plugin_context

    case = artifact_replicas
    service = ScheduleService(case.a.app)
    files = case.a.app.artifact_service
    grants = OPERATIONS | {'schedule.create'}
    plugin = await plugin_context(case, operations=grants)
    foreign = await plugin_context(case, 'other', grants)
    key = (await files.create(plugin, 'note.md', b'same installation'))['id']
    with pytest.raises(FileNotFoundError):
        await service.create_schedule(foreign, _task(key))
    with pytest.raises(PermissionDeniedError):
        await service.create_schedule(replace(plugin, allowed_operation_ids=grants - {'artifact.read'}), _task(key))
    task = (await service.create_schedule(plugin, _task(key)))['uuid']
    grant = await _dispatch(case, service, task)
    run = await _start_run(case)
    await files.bind_run_inputs(grant.sender, run, [key], hold=grant.hold, required=grant.required)
    assert (await files.read_bound_run_inputs(run, [key]))[key]['content'] == b'same installation'
    await files.release_run_inputs(run)
    installation = PluginSetting.installation_uuid == plugin.principal.installation_uuid
    async with case.a.app.persistence_mgr.tenant_uow(plugin.workspace_uuid) as uow:
        await uow.execute(
            sa.update(PluginSetting)
            .where(installation)
            .values(
                permission_grants={'workspace_operations': sorted(grants - {'artifact.retain'}), 'capabilities': []}
            )
        )
    with pytest.raises(InputBindingDenied) as denied:
        await _dispatch(case, service, task)
    assert isinstance(denied.value.__cause__, PermissionDeniedError)
    with pytest.raises(InputBindingDenied) as denied:
        await files.bind_run_inputs(grant.sender, run, [key], hold=grant.hold, required=grant.required)
    assert isinstance(denied.value.__cause__, PermissionDeniedError)
    async with case.a.app.persistence_mgr.tenant_uow(plugin.workspace_uuid) as uow:
        await uow.execute(sa.delete(PluginSetting).where(installation))
    system = replace(case.a.context, trigger_principal=PrincipalContext(PrincipalType.SYSTEM))
    assert await files.collect_expired(system) == 0
    assert not await _pins(case, key)


async def test_file_task_requires_host_hold_and_private_execution(artifact_replicas):
    case = artifact_replicas
    service = ScheduleService(case.a.app)
    files = case.a.app.artifact_service
    key = (await files.create(case.context, 'file.txt', b'sample'))['id']
    for change in ({'sandbox_group': 'shared'}, {'sandbox_scope': 'shared'}, {'conversation_mode': 'target_session'}):
        spec = _task(key)
        spec['action_spec'].update(change)
        with pytest.raises(ValueError):
            await service.create_schedule(case.context, spec)
    for ids in ([key, key], [f'art_{i:032x}' for i in range(21)]):
        with pytest.raises(ValueError, match='20 unique'):
            await service.create_schedule(case.context, _task(*ids))
    # An old serialized action with no Host-created hold never becomes an input grant.
    values = service._schedule_values(_task(key))
    values['created_by'] = f'schedule:member:{case.context.account_uuid}'
    row = await service.repository.create_task(case.context.workspace_uuid, values)
    with pytest.raises(InputBindingDenied) as denied:
        await _dispatch(case, service, row.uuid)
    assert isinstance(denied.value.__cause__, PermissionDeniedError)
    assert not await _pins(case, key)
    await service.update_schedule(case.context, row.uuid, {'action_spec': _task(key)['action_spec']})
    assert (await _dispatch(case, service, row.uuid)).ids == {key}
    await service.update_schedule(case.context, row.uuid, {'action_spec': _task()['action_spec']})
    assert not await _pins(case, key)


async def test_plugin_grant_loses_dispatch_permission_before_run_binding(artifact_replicas):
    from langbot.pkg.entity.persistence.plugin import PluginSetting
    from tests.integration.storage.test_plugin_artifacts import OPERATIONS, plugin_context

    case = artifact_replicas
    service = ScheduleService(case.a.app)
    plugin = await plugin_context(case, operations=OPERATIONS | {'schedule.create'})
    key = (await case.a.app.artifact_service.create(plugin, 'private.txt', b'private'))['id']
    task = (await service.create_schedule(plugin, _task(key)))['uuid']
    run = await _start_run(case)
    inputs = RunInputs(lambda *_: True)
    inputs.grant = await _dispatch(case, service, task)
    inputs.register(None, {})
    async with case.a.app.persistence_mgr.tenant_uow(plugin.workspace_uuid) as uow:
        await uow.execute(
            sa.update(PluginSetting)
            .where(PluginSetting.installation_uuid == plugin.principal.installation_uuid)
            .values(permission_grants={'workspace_operations': sorted(OPERATIONS), 'capabilities': []})
        )
    with pytest.raises(PermissionError) as denied:
        await inputs.bind(case.a.app, None, run)
    assert isinstance(denied.value.__cause__, PermissionDeniedError)
    assert [p['holder_type'] for p in await _pins(case, key)] == ['task_input']


async def test_manual_task_without_scheduler_reuses_grant_and_survives_release(artifact_replicas):
    from langbot_plugin.api.entities.builtin.runner.input import AgentInput

    case = artifact_replicas
    files, caller = case.a.app.artifact_service, case.context
    key = (await files.create(caller, 'source.csv', b'first,second'))['id']
    task = str(uuid.uuid4())
    async with case.a.app.persistence_mgr.tenant_uow(caller.workspace_uuid) as uow:
        await files.replace_input_holds(uow, caller, InputHold.task(task), [key])
    inputs = RunInputs(lambda *_: True)
    event_input = AgentInput(text='read')
    inputs.grant = await InputGrant.for_task(
        files, case.a.context, caller, [key], event_input, hold=InputHold.task(task)
    )
    assert [file.ref for file in event_input.attachments] == [key]
    inputs.register(None, {})
    run = await _start_run(case)
    assert await inputs.bind(case.a.app, None, run)
    async with case.a.app.persistence_mgr.tenant_uow(caller.workspace_uuid) as uow:
        await files.replace_input_holds(uow, caller, InputHold.task(task), [])
    assert (await files.read_bound_run_inputs(run, [key]))[key]['content'] == b'first,second'
    await files.release_run_inputs(run)
    assert not await _pins(case, key)
    with pytest.raises(InputBindingDenied):
        await InputGrant.for_task(files, case.a.context, caller, [key], event_input, hold=InputHold.task(task))


async def test_manual_trigger_can_recover_accepted_receipt_without_redispatch(artifact_replicas):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import Mock
    from langbot.pkg.api.http.controller.groups.schedules import SchedulesRouterGroup

    case = artifact_replicas
    caller = case.context
    service = ScheduleService(case.a.app)
    task = (await service.create_schedule(caller, _task()))['uuid']
    path = f'/api/v1/schedules/{task}/trigger'
    case.a.app.schedule_service = service
    await SchedulesRouterGroup(case.a.app, case.a.client.app).initialize()
    # Hold the first request after admission. A second process can see running
    # before the Runner has even started, but must never start the attempt again.
    other = ScheduleService(case.b.app)
    started = Mock()
    for app in (case.a.app, case.b.app):
        app.scheduler_mgr = SimpleNamespace(start_run=started)
    key = 'manual-concurrent-request'
    headers = {**case.headers, 'Idempotency-Key': key}

    async def submit():
        response = await case.a.client.post(path, headers=headers)
        assert response.status_code == 200
        return (await response.get_json())['data']

    first, second = await asyncio.gather(submit(), submit())
    assert first['uuid'] == second['uuid']
    started.assert_called_once()
    assert key not in str(first)
    replay = await other.trigger_schedule(caller, task, idempotency_key=key)
    assert replay['uuid'] == first['uuid'] and replay['status'] == 'running'
    await other.repository.complete_run(caller.workspace_uuid, first['uuid'], 'completed')
    assert (await submit())['status'] == 'completed'
    started.assert_called_once()
    # A fresh click has no key. A different named credential has a separate key space.
    next_run = await service.trigger_schedule(caller, task)
    foreign, _, _ = await _key_manager(case)
    with pytest.raises(PermissionError):
        await service.trigger_schedule(foreign, task, idempotency_key=key)
    assert next_run['uuid'] != first['uuid']
    key_task = (await service.create_schedule(foreign, _task()))['uuid']
    a = await service.trigger_schedule(foreign, key_task, idempotency_key=key)
    b = await service.trigger_schedule(caller, key_task, idempotency_key=key)
    assert a['uuid'] != b['uuid']
    assert started.call_count == 4
    assert (await case.a.client.post(path, headers={**case.headers, 'Idempotency-Key': 'x' * 129})).status_code == 400
