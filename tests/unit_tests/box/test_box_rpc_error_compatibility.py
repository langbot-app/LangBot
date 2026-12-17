import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.box.client import ActionRPCBoxClient
from langbot_plugin.box.errors import BoxError, BoxExecutionInterruptedError
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.entities.io.errors import ActionCallError, ActionCallTimeoutError

from langbot.pkg.box.schedule_executor import BoxScriptScheduledExecutor
from langbot.pkg.schedule.spi import ErrorBucket, ScheduledExecutionContext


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
