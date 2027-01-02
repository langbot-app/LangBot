from dataclasses import replace
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.box.actions import LangBotToBoxAction
from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.e2b_backend import E2BSandboxBackend
from langbot_plugin.box.error_codec import encode_box_error
from langbot_plugin.box.errors import (
    BoxError,
    BoxExecutionInterruptedError,
    BoxExecutionOutcomeUnknownError,
)
from langbot_plugin.box.models import BoxExecutionResult, BoxExecutionStatus, BoxSpec
from langbot_plugin.entities.io.errors import ActionCallError, ActionCallTimeoutError

from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.box.schedule_executor import BoxScriptScheduledExecutor
from langbot.pkg.box.service import BoxService
from langbot.pkg.schedule.engine import SchedulerEngine
from langbot.pkg.schedule.spi import ErrorBucket, ScheduledExecutionContext
from langbot.pkg.workspace.errors import WorkspaceGenerationMismatchError
from tests.utils.box import BOX_CONTEXT, make_app, make_query


def context(**spec):
    return ScheduledExecutionContext(
        workspace_uuid='ws',
        task_uuid='task',
        run_uuid='run',
        occurrence_key='occ',
        trigger_source='schedule',
        scheduled_for=None,
        timeout_seconds=60,
        action_type='box_script',
        action_spec={'type': 'box_script', 'language': 'bash', 'script_body': 'echo ok', **spec},
    )


pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    'phase,details',
    [
        ('execution', {'retired_generation': 'g1'}),
        ('cleanup', {'retired_generation': 'g1'}),
        ('transport', {'retired_generation': 'g1'}),
        ('unknown', {'retired_generation': 'g1'}),
        ('preflight', {}),
        ('preflight', {'retired_generation': ''}),
        ('preflight', {'retired_generation': '   '}),
    ],
)
async def test_invalid_timeout_retirement_never_replays_exec(phase, details):
    wire = {'v': 1, 'code': 'BoxSessionRetiredByTimeoutError', 'phase': phase, 'details': details}
    rpc = AsyncMock(side_effect=ActionCallError('BoxSessionRetiredByTimeoutError: gone', {'box_error': wire}))
    client = ActionRPCBoxClient(logging.getLogger(__name__))
    client.set_handler(SimpleNamespace(call_action=rpc))
    service = BoxService(make_app(Mock()), client=client)
    service._available = True
    service._recover_timed_out_binding = AsyncMock()
    query = make_query()
    run_context(query).box.binding.handle = replace(run_context(query).box.binding.handle, generation='g1')
    run_context(query).box.binding.timeout_recovery_supported = True

    with pytest.raises(BoxError) as raised:
        await service.execute_spec_payload({'cmd': 'once'}, query)
    assert type(raised.value) is BoxError
    service._recover_timed_out_binding.assert_not_awaited()
    rpc.assert_awaited_once()
    assert rpc.await_args.args[0] == LangBotToBoxAction.EXEC
    assert rpc.await_args.args[1]['expected_session_generation'] == 'g1'


async def test_schedule_e2b_connection_loss_after_dispatch_is_not_retryable():
    backend = E2BSandboxBackend(Mock())
    run = AsyncMock(side_effect=ConnectionResetError('connection dropped'))
    backend._connect_session = AsyncMock(return_value=SimpleNamespace(commands=SimpleNamespace(run=run)))

    async def dispatch(action, payload, **kwargs):
        spec = BoxSpec.model_validate(payload)
        try:
            await backend.exec(backend._session_info(spec, 'sandbox'), spec)
        except BoxError as exc:
            raise ActionCallError(f'BoxError: {exc}', {'box_error': encode_box_error(exc)}) from exc

    rpc = AsyncMock(side_effect=dispatch)
    client = ActionRPCBoxClient(logging.getLogger(__name__))
    client.set_handler(SimpleNamespace(call_action=rpc))

    async def execute(_, payload):
        return await client.execute(BoxSpec.model_validate(payload))

    box = SimpleNamespace(enabled=True, execute_in_context=execute)
    executor = BoxScriptScheduledExecutor(SimpleNamespace(), box_service=box, delivery_service=AsyncMock())
    result = await executor.execute(context())
    assert result.error_bucket == ErrorBucket.DELIVERY_UNKNOWN
    run.assert_awaited_once()
    rpc.assert_awaited_once()
    assert rpc.await_args.args[0] == LangBotToBoxAction.EXEC

    repository = SimpleNamespace(schedule_retry=AsyncMock(return_value=None))
    await SchedulerEngine(repository)._maybe_retry({'retry_policy_json': {'max_attempts': 3}}, {'attempt': 1}, result)
    repository.schedule_retry.assert_not_called()


@pytest.mark.parametrize('status', [BoxExecutionStatus.COMPLETED, BoxExecutionStatus.TIMED_OUT])
async def test_schedule_delivery_failure_does_not_retry_script(status):
    class DeliveryUnavailable(ConnectionError):
        bucket = ErrorBucket.TEMPORARY_UNAVAILABLE

    execute = AsyncMock(return_value={'status': status, 'exit_code': 0, 'stdout': 'output\n'})
    box = SimpleNamespace(enabled=True, execute_in_context=execute)
    delivery = SimpleNamespace(deliver=AsyncMock(side_effect=DeliveryUnavailable('HTTP 503')))
    executor = BoxScriptScheduledExecutor(SimpleNamespace(), box_service=box, delivery_service=delivery)
    result = await executor.execute(
        context(output_policy={'mode': 'bot_target', 'bot_uuid': 'bot', 'target': {'type': 'group', 'id': 'g'}})
    )
    assert result.error_bucket == ErrorBucket.DELIVERY_UNKNOWN
    assert result.status_reason == 'output_delivery_failed'
    assert result.result_summary == 'output'
    assert result.error_message == 'HTTP 503'
    delivery.deliver.assert_awaited_once()
    repository = SimpleNamespace(schedule_retry=AsyncMock(return_value=None))
    await SchedulerEngine(repository)._maybe_retry({'retry_policy_json': {'max_attempts': 3}}, {'attempt': 1}, result)
    repository.schedule_retry.assert_not_called()
    execute.assert_awaited_once()


async def test_schedule_post_execution_workspace_change_is_not_retryable():
    app = make_app(Mock())
    client = ActionRPCBoxClient(logging.getLogger(__name__))
    client.execute = AsyncMock(
        return_value=BoxExecutionResult(
            session_id='scheduled-task',
            backend_name='docker',
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            duration_ms=1,
        )
    )
    service = BoxService(app, client=client)
    service._available = True
    service.resolve_workspace_selection = AsyncMock(return_value=service._selection('docker', {}, {}))
    service._validated_execution_context = AsyncMock(
        side_effect=[BOX_CONTEXT, WorkspaceGenerationMismatchError('placement changed')]
    )
    executor = BoxScriptScheduledExecutor(app, box_service=service, delivery_service=AsyncMock())
    result = await executor.execute(context())
    assert result.error_bucket == ErrorBucket.DELIVERY_UNKNOWN
    assert 'workspace validation failed: placement changed' in result.error_message
    client.execute.assert_awaited_once()


async def test_missing_resolver_prevents_dispatch():
    box = SimpleNamespace(enabled=True, execute_in_context=AsyncMock())
    executor = BoxScriptScheduledExecutor(SimpleNamespace(), box_service=box, delivery_service=AsyncMock())
    result = await executor.execute(context(secret_refs=['vault/key']))
    assert result.error_bucket == ErrorBucket.PERMANENT_INVALID
    assert result.error_message == 'secret resolver is unavailable'
    box.execute_in_context.assert_not_called()


@pytest.mark.parametrize(
    'policy', [{}, {'_cloud_managed': True}, {'managed_admission_required': True}, {'requires_managed_admission': True}]
)
async def test_session_ownership_and_secret_resolution(policy):
    execute = AsyncMock(return_value={'status': 'completed', 'exit_code': 0})
    app = SimpleNamespace(
        box_service=SimpleNamespace(enabled=True, execute_in_context=execute, **policy),
        secret_resolver=SimpleNamespace(resolve=AsyncMock(return_value='resolved')),
    )
    result = await BoxScriptScheduledExecutor(app, delivery_service=AsyncMock()).execute(context(secret_refs=['key']))
    assert result.status == 'completed'
    payload = execute.await_args.args[1]
    assert payload['env'] == {'LANGBOT_SECRET_REF_0': 'resolved'}
    assert payload['session_id'] == 'scheduled-task'


@pytest.mark.parametrize(
    'error,bucket',
    [
        (
            ActionCallError(
                'BoxError: Box execution timed out and session cleanup failed: Failed to stop E2B sandbox',
                {'box_error': encode_box_error(BoxExecutionOutcomeUnknownError('cleanup failed'))},
            ),
            ErrorBucket.DELIVERY_UNKNOWN,
        ),
        (ActionCallTimeoutError('late'), ErrorBucket.DELIVERY_UNKNOWN),
        (ActionCallError('BoxExecutionInterruptedError: lost'), ErrorBucket.DELIVERY_UNKNOWN),
        (
            ActionCallError(
                'BoxError: lost',
                {
                    'box_error': {
                        'v': 1,
                        'phase': 'transport',
                        'code': 'BoxExecutionInterruptedError',
                        'details': {},
                    }
                },
            ),
            ErrorBucket.DELIVERY_UNKNOWN,
        ),
        (ActionCallError('BoxExecutionOutcomeUnknownError: late'), ErrorBucket.DELIVERY_UNKNOWN),
        (ActionCallError('BoxStalePlacementError: stale'), ErrorBucket.PERMISSION_DENIED),
        (
            ActionCallError(
                'BoxError: late',
                {
                    'box_error': {
                        'v': 1,
                        'phase': 'transport',
                        'code': 'BoxExecutionOutcomeUnknownError',
                        'details': {},
                    }
                },
            ),
            ErrorBucket.DELIVERY_UNKNOWN,
        ),
        (ActionCallError('BoxFenceCapacityError: full'), ErrorBucket.TEMPORARY_UNAVAILABLE),
        (ActionCallError('BoxError: guest BoxExecutionOutcomeUnknownError: late'), ErrorBucket.TEMPORARY_UNAVAILABLE),
        (ConnectionError('lost'), ErrorBucket.DELIVERY_UNKNOWN),
        (OSError('lost'), ErrorBucket.DELIVERY_UNKNOWN),
        (BoxError('generic'), ErrorBucket.TEMPORARY_UNAVAILABLE),
    ],
)
async def test_schedule_rpc_error_classification(error, bucket):
    client = ActionRPCBoxClient(logging.getLogger(__name__))
    rpc = AsyncMock(side_effect=error)
    client.set_handler(SimpleNamespace(call_action=rpc))

    async def execute(_, payload):
        return await client.execute(BoxSpec.model_validate(payload))

    box = SimpleNamespace(enabled=True, execute_in_context=execute)
    result = await BoxScriptScheduledExecutor(SimpleNamespace(), box_service=box, delivery_service=AsyncMock()).execute(
        context()
    )
    assert result.error_bucket == bucket
    rpc.assert_awaited_once()
    assert rpc.await_args.args[0] == LangBotToBoxAction.EXEC


async def test_schedule_direct_interrupted_error_is_delivery_unknown():
    box = SimpleNamespace(
        enabled=True,
        execute_in_context=AsyncMock(side_effect=BoxExecutionInterruptedError('stream lost')),
    )
    result = await BoxScriptScheduledExecutor(SimpleNamespace(), box_service=box, delivery_service=AsyncMock()).execute(
        context()
    )
    assert result.error_bucket == ErrorBucket.DELIVERY_UNKNOWN


@pytest.mark.parametrize('custom_scope', [True, False])
async def test_scheduled_session_scope_respects_custom_scope_grant(tmp_path, custom_scope):
    import datetime as dt
    from langbot_plugin.box.models import BoxHostMountMode, SandboxAdmissionGrant, SandboxAdmissionPolicy
    from langbot_plugin.box.runtime import BoxRuntime
    from langbot_plugin.box.tenancy import namespace_session_id
    from langbot_plugin.entities.io.context import ActionContext

    runtime = BoxRuntime(logging.getLogger(__name__), data_dir=tmp_path)
    runtime.init(
        {
            'backend': 'opensandbox',
            'admission': SandboxAdmissionPolicy(
                required=True,
                required_backend='opensandbox',
                logical_session_id='global',
                read_only_rootfs=False,
            ).model_dump(),
        }
    )
    ctx = ActionContext(instance_uuid='inst', workspace_uuid='ws', placement_generation=1)
    grant = SandboxAdmissionGrant(
        instance_uuid='inst',
        workspace_uuid='ws',
        execution_generation=1,
        entitlement_revision=1,
        expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=60),
        max_sessions=2,
        max_managed_processes=0,
        custom_scope=custom_scope,
    )
    spec = BoxSpec(
        session_id='scheduled-task-1',
        backend='opensandbox',
        host_path_mode=BoxHostMountMode.READ_WRITE,
    )
    admitted = runtime._normalize_admitted_spec(spec, ctx, grant)
    expected = namespace_session_id(ctx, 'scheduled-task-1' if custom_scope else 'global')
    assert admitted.session_id == expected
