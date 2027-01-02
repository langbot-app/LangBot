"""A queued AgentRun owns its inputs independently of active runs and other holders."""
# ruff: noqa: F811

from dataclasses import replace
import uuid

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.runner.input import AgentInput

from langbot.pkg.agent.runner.run_inputs import InputGrant, RunInputs
from langbot.pkg.api.authz import Permission, PermissionDeniedError
from langbot.pkg.api.context import PrincipalContext, PrincipalType
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.apikey import ApiKey
from langbot.pkg.entity.persistence.workspace import WorkspaceMembership
from langbot.pkg.storage.artifact_references import InputHold
from langbot.pkg.storage.artifacts import InputBindingDenied
from langbot.pkg.utils.execution_lease import host_execution_lease
from tests.integration.storage.test_artifact_management import _key_manager, _pins
from tests.integration.storage.test_artifact_run_inputs import _run_context
from tests.integration.storage.test_artifact_run_outputs import _create, _end_run, _start_run
from tests.integration.storage.artifact_helpers import artifact_replicas, persistence_case, replicas  # noqa: F401


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _enqueue(case, sender, key, *, status='queued', prefix='eba_', holder=InputHold.queued):
    run_id = prefix + uuid.uuid4().hex
    async with case.a.app.persistence_mgr.tenant_uow(sender.workspace_uuid) as uow:
        await uow.execute(
            sa.insert(AgentRun).values(
                run_id=run_id,
                workspace_id=sender.workspace_uuid,
                runner_id='test',
                status=status,
            )
        )
        await case.a.app.artifact_service.replace_input_holds(uow.session, sender, holder(run_id), [key])
    return run_id


async def _activate(case, run_id):
    async with case.a.app.persistence_mgr.tenant_uow(case.context.workspace_uuid) as uow:
        await uow.execute(
            sa.update(AgentRun).where(AgentRun.run_id == run_id).values(status='running', **host_execution_lease())
        )
    return _run_context(case, run_id)


async def _inputs(case, sender, run_id, key):
    inputs = RunInputs(lambda *_: True)
    inputs.grant = await InputGrant.for_task(
        case.b.app.artifact_service,
        case.b.context,
        sender,
        [key],
        AgentInput(text='read'),
        hold=InputHold.queued(run_id),
        required_permission=Permission.RUNTIME_OPERATE,
    )
    inputs.register(None, {})
    return inputs


async def test_queued_publication_survives_parent_and_transfers_to_exact_live_run(artifact_replicas):
    case = artifact_replicas
    files = case.a.app.artifact_service
    parent = await _start_run(case)
    owner = case.context
    other, _, _ = await _key_manager(case)
    published, draft = [(await _create(case, parent, name))['id'] for name in ('report', 'draft')]
    await files.commit_run_outputs(parent, [published], manager_context=owner)
    with pytest.raises(FileNotFoundError):
        await _enqueue(case, owner, draft)
    run_id = await _enqueue(case, owner, published, prefix='opaque-')
    await files.release(owner, published)
    await _end_run(case, parent)
    inputs = await _inputs(case, owner, run_id, published)
    with pytest.raises(InputBindingDenied):
        await inputs.bind(case.b.app, None, await _start_run(case))
    assert [pin['holder_type'] for pin in await _pins(case, published)] == ['queued_input']
    child = await _activate(case, run_id)
    assert await inputs.bind(case.b.app, None, child)
    assert [pin['holder_type'] for pin in await _pins(case, published)] == ['run_input']
    assert (await files.read_bound_run_inputs(child, [published]))[published]['content']
    await files.release_run_inputs(child)
    assert not await _pins(case, published)
    assert (await files.get(owner, published))['expires_at']
    runs = [parent.trigger_principal.run_id, run_id]
    assert await files.published_outputs(owner, runs) == {runs[0]: [published]}
    assert await files.published_outputs(other, runs) == {}


@pytest.mark.parametrize('revoke', ['key', 'runtime', 'member'])
async def test_revocation_and_rollback_preserve_other_queue_and_schedule_holds(artifact_replicas, revoke):
    case = artifact_replicas
    files = case.a.app.artifact_service
    sender = case.context
    if revoke != 'member':
        sender, _, identity = await _key_manager(case, scopes=('resource.view', 'resource.manage', 'runtime.operate'))
    key = (await files.create(sender, 'input.txt', b'payload'))['id']
    queued = await _enqueue(case, sender, key)
    ordinary = await _enqueue(case, sender, key, status='completed', prefix='', holder=InputHold.task)
    terminal = await _enqueue(case, sender, key, status='cancelled')
    run_id = await _enqueue(case, sender, key, prefix='opaque-')
    inputs = await _inputs(case, sender, run_id, key)
    run = await _activate(case, run_id)
    async with case.a.app.persistence_mgr.tenant_uow(sender.workspace_uuid) as uow:
        if revoke == 'member':
            await uow.execute(
                sa.update(WorkspaceMembership)
                .where(
                    WorkspaceMembership.workspace_uuid == sender.workspace_uuid,
                    WorkspaceMembership.account_uuid == sender.account_uuid,
                )
                .values(role='viewer')
            )
        else:
            changes = {'status': 'revoked'} if revoke == 'key' else {'scopes': ['resource.view', 'resource.manage']}
            await uow.execute(sa.update(ApiKey).where(ApiKey.uuid == identity).values(**changes))
    with pytest.raises(InputBindingDenied) as refused:
        await inputs.bind(case.a.app, None, run)
    if revoke != 'key':
        expected = Permission.RUNTIME_OPERATE if revoke == 'runtime' else Permission.RESOURCE_MANAGE
        assert isinstance(refused.value.__cause__, PermissionDeniedError)
        assert refused.value.__cause__.permission == expected
    with pytest.raises(RuntimeError, match='roll back'):
        async with case.a.app.persistence_mgr.tenant_uow(sender.workspace_uuid) as uow:
            await files.replace_input_holds(uow.session, sender, InputHold.queued(queued), [])
            raise RuntimeError('roll back')
    assert {p['holder_id'] for p in await _pins(case, key)} == {queued, terminal, ordinary}
    await _end_run(case, run)
    maintenance = replace(case.a.context, trigger_principal=PrincipalContext(PrincipalType.SYSTEM))
    await files.collect_expired(maintenance)
    assert {p['holder_id'] for p in await _pins(case, key)} == {queued, ordinary}


async def test_gc_uses_actual_holder_not_the_format_of_a_run_id(artifact_replicas):
    case = artifact_replicas
    service, owner = case.a.app.artifact_service, case.context
    key = (await service.create(owner, 'data.txt', b'data'))['id']
    queued = await _enqueue(case, owner, key, status='timeout', prefix='opaque-')
    long_lived = await _enqueue(case, owner, key, status='completed', prefix='eba_', holder=InputHold.task)
    historical = await _start_run(case, 'eba_' + uuid.uuid4().hex)
    await service.bind_run_inputs(owner, historical, [key])
    # A scheduled task and a queue entry can have the exact same opaque identifier.
    async with case.a.app.persistence_mgr.tenant_uow(owner.workspace_uuid) as uow:
        await service.replace_input_holds(uow, owner, InputHold.task(queued), [key])
    system = replace(case.a.context, trigger_principal=PrincipalContext(PrincipalType.SYSTEM))
    await service.collect_expired(system)
    assert {(pin['holder_type'], pin['holder_id']) for pin in await _pins(case, key)} == {
        ('task_input', queued),
        ('task_input', long_lived),
        ('run_input', historical.trigger_principal.run_id),
    }
    assert (await service.read_bound_run_inputs(historical, [key]))[key]['content'] == b'data'
    assert (await service.get(owner, key))['expires_at'] is None


async def test_claim_and_cancellation_cannot_consume_a_durable_task_with_the_same_id(artifact_replicas):
    case = artifact_replicas
    files, owner = case.a.app.artifact_service, case.context
    key = (await files.create(owner, 'report.txt', b'report'))['id']
    run_id = await _enqueue(case, owner, key, prefix='external-')
    durable = InputHold.task(run_id)
    inputs = await _inputs(case, owner, run_id, key)
    async with case.a.app.persistence_mgr.tenant_uow(owner.workspace_uuid) as uow:
        await files.replace_input_holds(uow, owner, durable, [key])
        await uow.execute(
            sa.update(AgentRun)
            .where(AgentRun.run_id == run_id)
            .values(
                status='claimed',
                claimed_by_runtime_id='worker',
                claim_token='first-claim',
                claim_lease_expires_at=host_execution_lease()['execution_lease_expires_at'],
            )
        )
    # A remote claim is a live lease for legacy runtime operations, but is not a started queue consumer.
    with pytest.raises(InputBindingDenied):
        await inputs.bind(case.a.app, None, _run_context(case, run_id))
    assert {p['holder_type'] for p in await _pins(case, key)} == {'task_input', 'queued_input'}
    run = await _activate(case, run_id)
    async with case.a.app.persistence_mgr.tenant_uow(owner.workspace_uuid) as uow:
        await uow.execute(
            sa.update(AgentRun).where(AgentRun.run_id == run_id).values(cancel_requested_at=sa.func.now())
        )
    with pytest.raises(InputBindingDenied):
        await inputs.bind(case.a.app, None, run)
    assert [p['holder_type'] for p in await _pins(case, key)] == ['task_input']
    # A recurring task can bind a later run without consuming its own selection.
    retry = await _start_run(case)
    await files.bind_run_inputs(owner, retry, [key], hold=durable)
    assert {p['holder_type'] for p in await _pins(case, key)} == {'task_input', 'run_input'}
    await files.release_run_inputs(retry)
    assert [p['holder_type'] for p in await _pins(case, key)] == ['task_input']


async def test_only_queue_and_task_holds_can_be_selected_before_a_run():
    for invalid in ('principal', 'run_input', 'read_lease'):
        with pytest.raises(ValueError):
            InputHold(invalid, 'opaque')
    with pytest.raises(ValueError):
        InputHold.queued('')
