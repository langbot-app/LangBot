from __future__ import annotations

import asyncio
import hashlib
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pydantic
import pytest

from langbot_plugin.box.errors import BoxAdmissionError, BoxValidationError
from langbot_plugin.box.models import (
    BoxExecutionResult,
    BoxExecutionStatus,
    BoxSpec,
    SandboxAdmissionPolicy,
)
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.entities.io.context import ActionContext

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.box.billing import SandboxBilling
from langbot.pkg.box.service import BoxService
from langbot.pkg.cloud.entitlements import EntitlementResolver, EntitlementSnapshot
from langbot.pkg.cloud.sandbox_config import (
    CloudSandboxConfigSnapshot,
    CloudSandboxConfigSyncService,
)
from tests.utils.artifact_store import _artifact_store  # noqa: F401 -- fixture
from tests.utils.box import InProcessBoxRuntimeClient, make_app


_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=3,
    entitlement_revision=7,
)


def _platform_snapshot(
    *,
    enabled: bool = True,
    api_url: str = 'https://api.cubesandbox.example',
    sandbox_url: str = 'https://sandbox.cubesandbox.example',
    api_key: str = 'platform_secret_e2b_key',
    min_balance_credits: int = 5000,
) -> CloudSandboxConfigSnapshot:
    return CloudSandboxConfigSnapshot(
        instance_uuid='instance-a',
        revision=3,
        enabled=enabled,
        api_url=api_url,
        sandbox_url=sandbox_url,
        api_key=pydantic.SecretStr(api_key),
        default_template='code-interpreter-v1',
        default_cpus=1.0,
        min_cpus=0.5,
        max_cpus=4.0,
        memory_mb_per_vcpu=2048,
        credits_per_vcpu_second=10,
        credits_per_gib_second=5,
        min_charge_seconds=10,
        min_balance_credits=min_balance_credits,
        display_name='LangBot Official Sandbox',
        display_description='Ready-to-run cloud microVM billed per second.',
        display_notice='First 10s billed minimum.',
        billing_rules_url='https://docs.langbot.app/sandbox-billing',
    )


def _entitlement_snapshot(*, managed: bool = True, sessions: int = 1) -> EntitlementSnapshot:
    return EntitlementSnapshot(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        entitlement_revision=7,
        status='active',
        not_before=1,
        expires_at=4_000_000_000,
        features={'managed_sandbox': managed},
        limits={'managed_sandbox_sessions': sessions, 'sandbox.units.max': 2},
    )


def test_cloud_timeout_requires_runtime_support_and_respects_profile():
    app = make_app(Mock(), profile='offline_readonly')
    app.deployment = SimpleNamespace(multi_workspace_enabled=True)
    policy = SandboxAdmissionPolicy(
        required=True,
        required_backend='opensandbox',
        workspace_backends=['e2b'],
        read_only_rootfs=False,
        workspace_quota_mb=32,
    )
    app.instance_config.data['box'].update(
        backend='opensandbox',
        opensandbox={'allow_writable_rootfs': True},
        runtime={'endpoint': 'ws://box:5410'},
        admission=policy.model_dump(),
        workspace_limit_caps={'timeout_sec': 240},
    )
    service = BoxService(app, client=Mock())
    assert service.workspace_limit_defaults()['timeout_sec'] == service.workspace_limit_caps()['timeout_sec'] == 60
    assert not service._limit_capabilities({'name': 'e2b'})['timeout_sec']
    supported = {'name': 'e2b', 'limit_capabilities': {'timeout_sec': True}}
    assert not service._limit_capabilities({**supported, 'name': 'docker'})['timeout_sec']
    assert service._limit_capabilities(supported)['timeout_sec']
    service.profile = service.profile.model_copy(update={'locked': frozenset({'timeout_sec'})})
    assert not service._limit_capabilities(supported)['timeout_sec']
    assert service.workspace_limit_defaults()['timeout_sec'] == service.profile.timeout_sec


def test_fixed_ratio_resource_normalization():
    cfg = _platform_snapshot()
    assert cfg.normalize_fixed_ratio_resources(None) == (1.0, 2048)
    assert cfg.normalize_fixed_ratio_resources(0.1) == (0.5, 1024)
    assert cfg.normalize_fixed_ratio_resources(2.0) == (2.0, 4096)
    assert cfg.normalize_fixed_ratio_resources(16.0) == (4.0, 8192)


@pytest.mark.asyncio
async def test_cloud_sandbox_config_sync_service_caches_latest_snapshot():
    snap1 = _platform_snapshot(min_balance_credits=5000)
    snap2 = _platform_snapshot(min_balance_credits=10000).model_copy(update={'revision': 4})

    class _Provider:
        def __init__(self):
            self.calls = 0

        async def fetch_sandbox_balance(self, instance_uuid, workspace_uuid):
            assert (instance_uuid, workspace_uuid) == ('instance-a', 'workspace-a')
            return 9000

        async def fetch_sandbox_config(self, instance_uuid: str) -> CloudSandboxConfigSnapshot:
            assert instance_uuid == 'instance-a'
            self.calls += 1
            return snap1 if self.calls == 1 else snap2

    ap = SimpleNamespace(logger=Mock())
    svc = CloudSandboxConfigSyncService(ap, _Provider(), 'instance-a', sync_interval_seconds=10)
    assert svc.get_config() is None
    assert (await svc.sync_once()) == snap1
    assert svc.get_config() == snap1
    assert (await svc.sync_once()) == snap2
    assert svc.get_config() == snap2
    assert await svc.get_balance('workspace-a') == 9000
    svc.provider.calls = 0
    with pytest.raises(ValueError, match='rolled back'):
        await svc.sync_once()
    svc._valid_until = 0
    assert svc.get_config() is None


@pytest.mark.asyncio
async def test_box_runtime_metering_emits_only_for_platform_and_checkpoints_without_overlap(monkeypatch, tmp_path):
    from langbot_plugin.box import e2b_backend

    monkeypatch.setattr(e2b_backend, '_check_e2b_available', lambda: True)
    remote = SimpleNamespace(
        create=AsyncMock(
            side_effect=[
                SimpleNamespace(sandbox_id='sbx-platform-1'),
                SimpleNamespace(sandbox_id='sbx-workspace-1'),
                SimpleNamespace(sandbox_id='sbx-local-1'),
            ]
        ),
        get_info=AsyncMock(return_value=SimpleNamespace(state='running', cpu_count=1, memory_mb=2048)),
        kill=AsyncMock(),
    )
    monkeypatch.setattr(e2b_backend, '_AsyncSandbox', remote)
    monkeypatch.setattr(
        e2b_backend.E2BSandboxBackend,
        'exec',
        AsyncMock(
            return_value=BoxExecutionResult(
                session_id='s',
                backend_name='e2b',
                status=BoxExecutionStatus.COMPLETED,
                exit_code=0,
                stdout='ok',
                stderr='',
                duration_ms=1,
            )
        ),
    )

    logger = Mock()
    runtime = BoxRuntime(logger, backends=[e2b_backend.E2BSandboxBackend(logger)], data_dir=tmp_path / 'box')
    runtime.init({'enabled': True, 'backend': 'e2b'})

    platform_ctx = ActionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)
    byo_ctx = ActionContext(instance_uuid='instance-a', workspace_uuid='workspace-byo', placement_generation=1)
    oss_ctx = ActionContext(instance_uuid='instance-a', workspace_uuid='workspace-oss', placement_generation=1)

    await runtime.execute(
        BoxSpec(
            session_id='sess-platform',
            backend='e2b',
            cmd='echo hi',
            credential_source='platform',
            sandbox_config_revision=3,
            cpus=1.0,
            memory_mb=2048,
            e2b_config={
                'api_url': 'https://api.example',
                'sandbox_url': 'https://sandbox.example',
                'api_key': 'plat-key',
                'template': 'base',
            },
        ),
        action_context=platform_ctx,
    )
    # Periodic checkpoint at +75s emits window_index 0, then final stop at +80.4s emits window_index 1.
    plat_session = runtime._sessions['sess-platform']
    started = plat_session.meter.started_at
    await runtime.emit_active_usage_checkpoints(now=started + 75.4)
    mid_records = runtime.peek_usage_records()
    assert len(mid_records) == 1
    assert mid_records[0]['window_index'] == 0
    assert mid_records[0]['duration_seconds'] == 75
    assert mid_records[0]['credential_source'] == 'platform'
    assert mid_records[0]['cpus'] == 1.0
    assert mid_records[0]['memory_mb'] == 2048

    runtime.ack_usage_records([mid_records[0]['event_id']])
    assert runtime.peek_usage_records() == []

    monkeypatch.setattr('langbot_plugin.box.runtime.time.time', lambda: started + 80.4)
    await runtime.delete_session('sess-platform')

    final_records = runtime.peek_usage_records()
    assert len(final_records) == 1
    assert final_records[0]['window_index'] == 1
    assert final_records[0]['duration_seconds'] == 6  # ceil(80.4 - (started + 75)) == 6
    runtime.ack_usage_records([final_records[0]['event_id']])

    # BYO ('workspace') and OSS ('local') sessions must never emit billing records.
    await runtime.execute(
        BoxSpec(
            session_id='sess-byo',
            backend='e2b',
            cmd='echo byo',
            credential_source='workspace',
            e2b_config={'api_key': 'byo-key', 'template': 'base'},
        ),
        action_context=byo_ctx,
    )
    await runtime.delete_session('sess-byo')

    await runtime.execute(
        BoxSpec(
            session_id='sess-oss',
            backend='e2b',
            cmd='echo oss',
            credential_source='local',
            e2b_config={'api_key': 'oss-key', 'template': 'base'},
        ),
        action_context=oss_ctx,
    )
    await runtime.delete_session('sess-oss')

    assert runtime.peek_usage_records() == []
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_box_service_cloud_platform_config_balance_gate_and_usage_flush(monkeypatch, tmp_path, artifact_store):
    from langbot_plugin.box import e2b_backend
    from langbot.pkg.box.runner import RunnerBoxService

    monkeypatch.delenv('E2B_API_KEY', raising=False)
    monkeypatch.setattr(e2b_backend, '_check_e2b_available', lambda: True)
    config = {
        'enabled': True,
        'backend': 'e2b',
        'runtime': {'endpoint': 'ws://box:5410'},
        'admission': SandboxAdmissionPolicy(required=True, required_backend='e2b', workspace_quota_mb=32).model_dump(),
    }
    logger = Mock()
    runtime = BoxRuntime(logger, backends=[e2b_backend.E2BSandboxBackend(logger)], data_dir=tmp_path / 'box')
    runtime.init(config)
    monkeypatch.setattr(runtime._managed_recovery, '_owned_ids', AsyncMock(return_value=set()))
    client = InProcessBoxRuntimeClient(logger, runtime, namespace_sessions=True)
    client.upsert_sandbox_admission_grant = runtime.upsert_sandbox_admission_grant
    client.revoke_sandbox_admission_grant = runtime.revoke_sandbox_admission_grant
    client.get_backends = runtime.get_backends
    client.peek_usage_records = AsyncMock(side_effect=runtime.peek_usage_records)
    client.ack_usage_records = AsyncMock(side_effect=runtime.ack_usage_records)
    client.finalize_usage = runtime.finalize_usage

    entitlement_provider = SimpleNamespace(
        get_workspace_entitlement=AsyncMock(return_value=_entitlement_snapshot(managed=True, sessions=1))
    )
    platform_cfg = _platform_snapshot(min_balance_credits=5000)
    platform_cfg.default_cpus = 0.5
    credits_state = {'balance': 10000}
    reported_batches: list[list[dict]] = []
    report_fail = {'fail': True}

    async def _get_workspace_credits(workspace_uuid: str) -> int:
        assert workspace_uuid == 'workspace-a'
        return credits_state['balance']

    async def _report_usage_events(events):
        if report_fail['fail']:
            raise RuntimeError('space unavailable')
        reported_batches.append([dict(item) for item in events])
        return {'accepted': len(events), 'inserted': len(events), 'duplicates': 0}

    app = SimpleNamespace(
        logger=logger,
        deployment=SimpleNamespace(multi_workspace_enabled=True),
        instance_config=SimpleNamespace(data={'box': config}),
        directory_projection_service=SimpleNamespace(require_ready=Mock()),
        entitlement_resolver=EntitlementResolver(_CONTEXT.instance_uuid, entitlement_provider),
        cloud_sandbox_config_service=SimpleNamespace(
            get_config=lambda: platform_cfg, get_balance=AsyncMock(side_effect=_get_workspace_credits)
        ),
        cloud_usage_reporter=SimpleNamespace(report_usage_events=AsyncMock(side_effect=_report_usage_events)),
    )
    await artifact_store(app, _CONTEXT)
    service = BoxService(app, client=client)
    await service.initialize()

    remote = SimpleNamespace(
        create=AsyncMock(return_value=SimpleNamespace(sandbox_id='plat-sbx-1')),
        get_info=AsyncMock(return_value=SimpleNamespace(state='running', cpu_count=0.5, memory_mb=1024)),
        kill=AsyncMock(),
    )
    monkeypatch.setattr(e2b_backend, '_AsyncSandbox', remote)
    monkeypatch.setattr(
        e2b_backend.E2BSandboxBackend, 'inspect_template', AsyncMock(return_value={'name': 'e2b', 'available': True})
    )
    monkeypatch.setattr(e2b_backend.E2BSandboxBackend, 'check_workspace_quota', AsyncMock())
    monkeypatch.setattr(
        e2b_backend.E2BSandboxBackend,
        'exec',
        AsyncMock(
            return_value=BoxExecutionResult(
                session_id='s',
                backend_name='e2b',
                status=BoxExecutionStatus.COMPLETED,
                exit_code=0,
                stdout='ok',
                stderr='',
                duration_ms=1,
            )
        ),
    )

    try:
        # 1. Settings API exposes only non-sensitive platform_sandbox summary and never leaks secrets.
        settings = await service.get_workspace_backend_settings(_CONTEXT)
        assert settings['e2b'] == {
            'api_url': '',
            'sandbox_url': '',
            'template': '',
            'api_key_configured': False,
            'source': 'deployment',
        }
        assert settings['platform_sandbox']['ready'] is True
        assert settings['platform_sandbox']['memory_mb_per_vcpu'] == 2048
        assert settings['platform_sandbox']['display_name'] == 'LangBot Official Sandbox'
        assert settings['platform_sandbox']['billing_rules_url'] == 'https://docs.langbot.app/sandbox-billing'
        assert 'api_key' not in settings['platform_sandbox']
        assert 'api_url' not in settings['platform_sandbox']
        assert 'sandbox_url' not in settings['platform_sandbox']
        assert 'platform_secret_e2b_key' not in str(settings)
        assert 'api.cubesandbox.example' not in str(settings)
        e2b = next(item for item in settings['backends'] if item['name'] == 'e2b')
        assert {key for key, allowed in e2b['limit_capabilities'].items() if allowed} == {'timeout_sec'}
        assert settings['limit_caps']['timeout_sec'] == settings['limit_defaults']['timeout_sec'] == 120
        for invalid in ({'timeout_sec': 121}, {'timeout_sec': 0}, {'idle_ttl_sec': 60}, {'cpus': 1}):
            with pytest.raises(BoxValidationError):
                await service.set_workspace_backend(_CONTEXT, 'e2b', e2b_source='platform', limits=invalid)
        saved = await service.set_workspace_backend(_CONTEXT, 'e2b', e2b_source='platform', limits={'timeout_sec': 45})
        assert saved['limits'] == {'timeout_sec': 45}

        # 2. Low balance rejects platform sandbox launch.
        credits_state['balance'] = 4999
        with pytest.raises(BoxAdmissionError, match='Insufficient credits'):
            await service.create_session(_CONTEXT, {})
        assert await service.get_sessions(_CONTEXT) == []
        credits_state['balance'] = None
        with pytest.raises(BoxAdmissionError, match='balance is unavailable'):
            await service.create_session(_CONTEXT, {})
        await service.get_workspace_backend_settings(
            _CONTEXT, refresh=True, e2b_source='platform', validate_e2b_template=True
        )
        assert e2b_backend.E2BSandboxBackend.inspect_template.await_args.kwargs['validate'] is False
        remote.create.assert_not_awaited()

        # 3. Sufficient balance launches using platform credentials & fixed ratio.
        credits_state['balance'] = 5000
        runner = RunnerBoxService(service)
        query = SimpleNamespace(_execution_context=_CONTEXT, query_id=1, variables={})
        box = await runner.acquire(_CONTEXT, {'reuse_key': 'global'}, query)
        await runner.bind(_CONTEXT, query, 'run-1', box['id'])
        credits_state['balance'] = 0
        await service.execute_tool({'command': 'echo hi'}, query)
        execute = e2b_backend.E2BSandboxBackend.exec
        assert execute.await_args.args[-1].timeout_sec == 45
        await service.execute_tool({'command': 'true', 'timeout_sec': 180}, query)
        assert execute.await_args.args[-1].timeout_sec == 45
        generation = execute.await_args.args[0].session_generation
        ref = hashlib.sha256(generation.encode()).hexdigest()[:16]
        requests = [call.args[0] for call in logger.info.call_args_list if 'LangBot Box request:' in call.args[0]]
        assert f'session_ref={ref}' in requests[-1]
        assert 'requested_timeout_sec=180 workspace_timeout_sec=45 policy_max_timeout_sec=120' in requests[-1]
        assert 'echo hi' not in str(requests)
        await service.execute_tool({'command': 'true', 'timeout_sec': 8}, query)
        assert execute.await_args.args[-1].timeout_sec == 8
        config['workspace_limit_caps'] = {'timeout_sec': 20}
        assert service.workspace_limit_caps()['timeout_sec'] == 20
        await service.execute_tool({'command': 'true', 'timeout_sec': 180}, query)
        assert execute.await_args.args[-1].timeout_sec == 20
        config.pop('workspace_limit_caps')
        cleared = await service.set_workspace_backend(_CONTEXT, 'e2b', e2b_source='platform', limits={})
        assert cleared['limits'] == {}
        await service.execute_tool({'command': 'true'}, query)
        assert execute.await_args.args[-1].timeout_sec == 120
        with pytest.raises(BoxAdmissionError, match='Insufficient credits'):
            await service.create_session(_CONTEXT, {})

        create_kwargs = remote.create.await_args.kwargs
        assert create_kwargs['api_key'] == 'platform_secret_e2b_key'
        assert create_kwargs['api_url'] == 'https://api.cubesandbox.example'
        assert create_kwargs['sandbox_url'] == 'https://sandbox.cubesandbox.example'
        assert create_kwargs['template'] == 'code-interpreter-v1'
        assert create_kwargs['allow_internet_access'] is False

        # Stop sessions inside runtime to emit usage record.
        for physical_id in list(runtime._sessions):
            await runtime.delete_session(physical_id)
        assert len(runtime.peek_usage_records()) == 1

        # 4. Failed report must NOT ack records; retrying succeeds and acks them with int quantity.
        with pytest.raises(RuntimeError, match='space unavailable'):
            await service.flush_cloud_sandbox_usage()
        assert len(runtime.peek_usage_records()) == 1

        report_fail['fail'] = False
        acked = await service.flush_cloud_sandbox_usage()
        assert acked == 1
        assert runtime.peek_usage_records() == []
        assert len(reported_batches) == 1
        sent = reported_batches[0][0]
        assert sent['metric'] == 'sandbox.compute_seconds'
        assert isinstance(sent['quantity'], int)
        assert sent['quantity'] >= 1
        assert sent['attributes']['credential_source'] == 'platform'
        assert sent['attributes']['sandbox_config_revision'] == 3
        assert sent['attributes']['cpus'] == 0.5
        assert sent['attributes']['memory_mb'] == 1024
        assert sent['attributes']['template'] == 'code-interpreter-v1'

        # 5. BYO workspace credentials bypass platform balance check even when balance is 0.
        credits_state['balance'] = 0
        await service.set_workspace_backend(
            _CONTEXT,
            'e2b',
            e2b_draft={
                'api_url': 'https://api.byo.example',
                'sandbox_url': 'https://sandbox.byo.example',
                'api_key': 'byo_key',
                'template': 'base',
            },
        )
        assert await service.require_workspace_sandbox(_CONTEXT) == _CONTEXT

        # 6. Non-destructive switching: switch back to platform (preserves saved BYO creds), then back to BYO.
        credits_state['balance'] = 8000
        plat_settings = await service.set_workspace_backend(_CONTEXT, 'e2b', e2b_source='platform')
        assert plat_settings['e2b']['source'] == 'deployment'
        assert plat_settings['e2b']['api_key_configured'] is True
        assert plat_settings['e2b']['api_url'] == 'https://api.byo.example'
        selection_plat = await service.resolve_workspace_selection(_CONTEXT)
        assert selection_plat.credential_source == 'platform'

        byo_settings = await service.set_workspace_backend(_CONTEXT, 'e2b', e2b_source='workspace')
        assert byo_settings['e2b']['source'] == 'workspace'
        assert byo_settings['e2b']['api_key_configured'] is True
        selection_byo = await service.resolve_workspace_selection(_CONTEXT)
        assert selection_byo.credential_source == 'workspace'
        assert selection_byo.e2b_config['api_key'] == 'byo_key'

        # The final slice must reach Space before closing the RPC transport.
        await service.set_workspace_backend(_CONTEXT, 'e2b', e2b_source='platform')
        from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
        from langbot.pkg.box.assistant import AssistantSandbox

        request = RequestContext(
            instance_uuid=_CONTEXT.instance_uuid,
            placement_generation=_CONTEXT.placement_generation,
            request_id='assistant-turn',
            auth_type='user-token',
            principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-a'),
            workspace=WorkspaceContext(_CONTEXT.workspace_uuid, 'member', 'owner', frozenset()),
        )
        paused = asyncio.Event()
        monkeypatch.setattr(
            e2b_backend.E2BSandboxBackend, 'pause_managed_session', AsyncMock(side_effect=lambda info: paused.set())
        )
        assistant = AssistantSandbox(service)
        async with assistant.turn():
            query = await assistant._open(request)
            await service.execute_tool({'command': 'true'}, query)
            assert runtime._units_used() == 2
        await asyncio.wait_for(paused.wait(), timeout=5)
        assert runtime._units_used() == 0
        await service.shutdown()
        assert len(reported_batches) == 2
        assert runtime.peek_usage_records() == []
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_free_plan_workspace_can_use_platform_sandbox_when_payg_ready_and_funded(
    monkeypatch, tmp_path, artifact_store
):
    from langbot_plugin.box import e2b_backend

    monkeypatch.delenv('E2B_API_KEY', raising=False)
    monkeypatch.setattr(e2b_backend, '_check_e2b_available', lambda: True)
    config = {
        'enabled': True,
        'backend': 'e2b',
        'runtime': {'endpoint': 'ws://box:5410'},
        'admission': SandboxAdmissionPolicy(required=True, required_backend='e2b', workspace_quota_mb=32).model_dump(),
    }
    logger = Mock()
    runtime = BoxRuntime(logger, backends=[e2b_backend.E2BSandboxBackend(logger)], data_dir=tmp_path / 'box')
    runtime.init(config)
    monkeypatch.setattr(runtime._managed_recovery, '_owned_ids', AsyncMock(return_value=set()))
    client = InProcessBoxRuntimeClient(logger, runtime, namespace_sessions=True)
    client.upsert_sandbox_admission_grant = runtime.upsert_sandbox_admission_grant
    client.revoke_sandbox_admission_grant = runtime.revoke_sandbox_admission_grant
    client.get_backends = runtime.get_backends

    entitlement_provider = SimpleNamespace(
        get_workspace_entitlement=AsyncMock(return_value=_entitlement_snapshot(managed=False, sessions=0))
    )
    platform_cfg = _platform_snapshot(min_balance_credits=5000)
    credits_state = {'balance': 1000}

    app = SimpleNamespace(
        logger=logger,
        deployment=SimpleNamespace(multi_workspace_enabled=True),
        instance_config=SimpleNamespace(data={'box': config}),
        directory_projection_service=SimpleNamespace(require_ready=Mock()),
        entitlement_resolver=EntitlementResolver(_CONTEXT.instance_uuid, entitlement_provider),
        cloud_sandbox_config_service=SimpleNamespace(
            get_config=lambda: platform_cfg, get_balance=AsyncMock(side_effect=lambda _w: credits_state['balance'])
        ),
        cloud_usage_reporter=SimpleNamespace(report_usage_events=AsyncMock()),
    )
    await artifact_store(app, _CONTEXT)
    service = BoxService(app, client=client)
    await service.initialize()
    try:
        selection = await service.resolve_workspace_selection(_CONTEXT)
        with pytest.raises(BoxAdmissionError, match='Insufficient credits'):
            await service.create_session(_CONTEXT, {})
        credits_state['balance'] = 5000
        await service._require_validated_workspace_sandbox(_CONTEXT, selection, may_create=True)
        service._billing.ready = False
        with pytest.raises(BoxAdmissionError, match='reporting is unavailable'):
            await service.create_session(_CONTEXT, {})
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_unavailable_workspace_does_not_block_later_pages():
    class Rejected(Exception):
        batch_rejected = True

    queue = [
        {
            'event_id': str(n),
            'workspace_uuid': 'inactive' if n == 0 else 'healthy',
            'credential_source': 'platform',
            'sandbox_config_revision': 3,
            'ended_at': '2026-12-10T12:00:00Z',
            'duration_seconds': 60,
        }
        for n in range(205)
    ]

    async def report(events):
        if any(event['workspace_uuid'] == 'inactive' for event in events):
            raise Rejected()
        return {'accepted': len(events)}

    async def ack(ids):
        queue[:] = [r for r in queue if r['event_id'] not in ids]
        return len(ids)

    app = make_app(Mock())
    app.cloud_usage_reporter = SimpleNamespace(report_usage_events=report)
    client = Mock()
    client.peek_usage_records = AsyncMock(side_effect=lambda limit, offset: queue[offset : offset + limit])
    client.ack_usage_records = ack
    service = BoxService(app, client=client)
    service._available = service._billing.ready = True
    assert await service.flush_cloud_sandbox_usage() == 204
    assert [r['event_id'] for r in queue] == ['0']
    app.cloud_usage_reporter.report_usage_events = AsyncMock(return_value={'accepted': 0})
    with pytest.raises(RuntimeError, match='confirm'):
        await service.flush_cloud_sandbox_usage()
    assert len(queue) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('cloud', [False, True], ids=['oss-byo', 'cloud-byo'])
async def test_unmetered_e2b_acquire_bind_execute(monkeypatch, tmp_path, artifact_store, cloud):
    from langbot_plugin.box import e2b_backend
    from langbot.pkg.box.runner import RunnerBoxService

    monkeypatch.setenv('E2B_API_KEY', 'static-test-key')
    monkeypatch.setattr(e2b_backend, '_check_e2b_available', lambda: True)
    remote = SimpleNamespace(create=AsyncMock(return_value=SimpleNamespace(sandbox_id='free')), kill=AsyncMock())
    command = AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout='ok', stderr=''))
    files = SimpleNamespace(write=AsyncMock(), read=AsyncMock())

    async def contents():
        yield files.write.await_args.args[1]

    files.read.return_value = contents()
    remote.connect = AsyncMock(
        return_value=SimpleNamespace(sandbox_id='free', commands=SimpleNamespace(run=command), files=files)
    )
    monkeypatch.setattr(e2b_backend, '_AsyncSandbox', remote)
    backend = e2b_backend.E2BSandboxBackend
    monkeypatch.setattr(backend, 'check_workspace_quota', AsyncMock())
    monkeypatch.setattr(backend, 'inspect_template', AsyncMock(return_value={'name': 'e2b', 'available': True}))
    config = {'enabled': True, 'backend': 'e2b', 'runtime': {'endpoint': 'ws://box:5410'}}
    if cloud:
        config = _opensandbox_config()
        config['admission']['workspace_backends'] = ['e2b']
        config['limits'] = {'max_units': 0}
    logger = Mock()
    runtime = BoxRuntime(logger, backends=[backend(logger)], data_dir=tmp_path / 'box')
    runtime.init(config)
    if cloud:
        monkeypatch.setattr(runtime, 'get_readiness', AsyncMock(return_value={'ready': True, 'mode': 'grant_enforced'}))
    monkeypatch.setattr(runtime._managed_recovery, '_owned_ids', AsyncMock(return_value=set()))
    client = InProcessBoxRuntimeClient(logger, runtime, namespace_sessions=True)
    client.upsert_sandbox_admission_grant = runtime.upsert_sandbox_admission_grant
    client.get_backends = runtime.get_backends
    if cloud:
        client.get_backend_info = AsyncMock(
            return_value={'name': 'opensandbox', 'available': True, 'readiness': {'mode': 'grant_enforced'}}
        )
    provider = SimpleNamespace(get_workspace_entitlement=AsyncMock(return_value=_entitlement_snapshot()))
    app = SimpleNamespace(
        logger=logger,
        deployment=SimpleNamespace(multi_workspace_enabled=cloud),
        instance_config=SimpleNamespace(data={'box': config}),
        directory_projection_service=SimpleNamespace(require_ready=Mock()),
        entitlement_resolver=EntitlementResolver(_CONTEXT.instance_uuid, provider),
        cloud_sandbox_config_service=SimpleNamespace(get_config=lambda: _platform_snapshot(enabled=False)),
    )
    await artifact_store(app, _CONTEXT)
    service = BoxService(app, client=client)
    await service.initialize()
    try:
        settings = await service.set_workspace_backend(_CONTEXT, 'e2b', e2b_draft={'api_key': 'workspace-test-key'})
        assert settings['effective_backend'] == 'e2b' and settings['e2b_configurable']
        runner = RunnerBoxService(service)
        query = SimpleNamespace(_execution_context=_CONTEXT, query_id=1, variables={})
        box = await runner.acquire(_CONTEXT, {'reuse_key': 'global'}, query)
        await runner.bind(_CONTEXT, query, 'test-run', box['id'])
        result = await service.execute_tool({'command': 'echo ok'}, query)
        assert result['stdout'] == 'ok'
        assert remote.create.await_args.kwargs['api_key'] == 'workspace-test-key'
        session = next(iter(runtime._sessions.values())).info
        context = service._action_context(_CONTEXT)
        await runtime.upload_file(session.session_id, '/workspace/hello.txt', b'hello', context)
        assert await runtime.download_file(session.session_id, '/workspace/hello.txt', context) == b'hello'
        await runtime.delete_session(session.session_id)
        remote.kill.assert_awaited()
    finally:
        await service.shutdown()
    assert runtime.peek_usage_records() == []


@pytest.mark.parametrize(
    ('name', 'version', 'ready'),
    [
        ('e2b', 1, False),
        ('e2b', True, False),
        ('e2b', 2, False),
        ('nsjail', 1, False),
        ('opensandbox', 1, False),
        ('opensandbox', 2, True),
        ('docker', 1, False),
    ],
)
def test_metering_requires_an_approved_backend_and_protocol(name, version, ready):
    ap = make_app(Mock())
    ap.cloud_usage_reporter = Mock()
    billing = SandboxBilling(ap, Mock())
    billing.configure({'name': name, 'sandbox_billing_version': version})
    assert billing.ready is ready
    ap.cloud_usage_reporter = None
    billing.configure({'name': name, 'sandbox_billing_version': version})
    assert not billing.ready


def test_platform_binding_checks_backend_and_revision_before_exposing_connection():
    ap = make_app(Mock())
    snapshot = _platform_snapshot()
    ap.cloud_sandbox_config_service = SimpleNamespace(get_config=lambda: snapshot)
    billing = SandboxBilling(ap, Mock())
    for backend, selected in [('opensandbox', snapshot), ('e2b', snapshot.model_copy(update={'revision': 99}))]:
        payload = {'backend': backend}
        with pytest.raises(BoxAdmissionError):
            billing.bind(payload, selected)
        assert payload == {'backend': backend}


async def test_concurrent_usage_flush_waits_for_ack_and_keeps_unconfirmed_records():
    ap = make_app(Mock())
    first_batch = asyncio.Event()
    release = asyncio.Event()

    async def send(events):
        first_batch.set()
        await release.wait()
        return {'accepted': len(events)}

    reporter = AsyncMock(side_effect=send)
    ap.cloud_usage_reporter = SimpleNamespace(report_usage_events=reporter)
    client = Mock()
    row = dict(
        event_id='w',
        workspace_uuid='ws',
        credential_source='platform',
        duration_seconds=9,
        ended_at='2026-12-12T00:00:00Z',
        api_key='should-not-export',
    )
    queue = [row, {**row, 'event_id': 'byo', 'credential_source': 'workspace'}]
    client.peek_usage_records = AsyncMock(side_effect=lambda **_: list(queue))

    async def ack(ids):
        assert ids == ['w']
        queue.remove(row)
        return 1

    client.ack_usage_records = AsyncMock(side_effect=ack)
    billing = SandboxBilling(ap, client)
    billing.configure({'name': 'opensandbox', 'sandbox_billing_version': 2})
    first = asyncio.create_task(billing.flush())
    await asyncio.wait_for(first_batch.wait(), 2)
    second = asyncio.create_task(billing.flush())
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(first, second) == [1, 0]
    reporter.assert_awaited_once()
    assert 'should-not-export' not in repr(reporter.await_args)
    assert [x['event_id'] for x in queue] == ['byo']
    client.ack_usage_records.assert_awaited_once()
    queue.append(row)
    reporter.side_effect = None
    reporter.return_value = {'accepted': True}
    with pytest.raises(RuntimeError, match='confirm'):
        await billing.flush()
    assert row in queue
    client.ack_usage_records.assert_awaited_once()


def test_workspace_backends_policy():
    from langbot.pkg.cloud.box_policy import cloud_box_policy

    config = _opensandbox_config()
    assert cloud_box_policy(config).workspace_backends == []
    config['admission']['workspace_backends'] = ['e2b']
    assert cloud_box_policy(config).model_dump()['workspace_backends'] == ['e2b']
    config['admission']['workspace_backends'] = ['docker']
    with pytest.raises(BoxAdmissionError):
        cloud_box_policy(config)


def test_cloud_workspace_e2b_endpoints():
    app = make_app(Mock())
    app.deployment = SimpleNamespace(multi_workspace_enabled=True)
    config = _opensandbox_config()
    config['admission'].update(workspace_backends=['e2b'], workspace_e2b_allowed_hosts=['*.e2b.app', 'custom.example'])
    app.instance_config.data['box'] = config
    service = BoxService(app, client=Mock())
    for url in ['https://api.e2b.app', 'https://CUSTOM.example.:443']:
        assert service._validate_workspace_e2b({'api_key': 'test', 'api_url': url}).api_url == url
    for key in ('api_url', 'sandbox_url'):
        with pytest.raises(BoxValidationError, match='operator approval'):
            service._validate_workspace_e2b({'api_key': 'test', key: 'https://e2b.app.unapproved.example'})


def test_signed_provider_limits_offer_and_binding():
    from langbot.pkg.cloud.box_policy import cloud_box_policy

    config = _opensandbox_config()
    assert cloud_box_policy(config).required_backend == 'opensandbox'
    config['admission']['read_only_rootfs'] = True
    with pytest.raises(BoxAdmissionError):
        cloud_box_policy(config)
    app = make_app(Mock())
    snap = _platform_snapshot()
    app.cloud_sandbox_config_service = SimpleNamespace(get_config=lambda: snap)
    billing = SandboxBilling(app, Mock())
    assert billing.offer('opensandbox') is None
    snap = CloudSandboxConfigSnapshot(
        instance_uuid='i', revision=5, backend='opensandbox', enabled=True, connection_id='a' * 64
    )
    assert billing.offer('e2b') is None
    assert billing.offer('opensandbox') is snap
    assert 'connection_id' not in snap.public_summary()
    payload = {'backend': 'opensandbox'}
    billing.bind(payload, snap)
    assert payload == {
        'backend': 'opensandbox',
        'credential_source': 'platform',
        'sandbox_config_revision': 5,
        'cpus': 1,
        'memory_mb': 2048,
        'platform_connection_id': 'a' * 64,
    }
    snap.default_cpus = 0.5
    assert billing.offer('opensandbox') is None


def test_cloud_switch_preserves_byo_until_workspace_chooses_platform():
    app = make_app(Mock())
    app.deployment = SimpleNamespace(multi_workspace_enabled=True)
    app.instance_config = SimpleNamespace(data={'box': _opensandbox_config()})
    snapshot = CloudSandboxConfigSnapshot(
        instance_uuid='instance-a', revision=5, backend='opensandbox', enabled=True, connection_id='a' * 64
    )
    app.cloud_sandbox_config_service = SimpleNamespace(get_config=lambda: snapshot)
    service = BoxService(app, client=Mock())
    saved = {'backend': 'e2b', 'e2b': {'config': {}}, 'limits': None}
    with pytest.raises(BoxAdmissionError, match='Workspace settings'):
        service._saved_selection('opensandbox', saved)
    assert service._saved_selection('opensandbox', {**saved, 'e2b_source': 'platform'}).credential_source == 'platform'
    assert service._saved_selection('opensandbox', {**saved, 'backend': 'opensandbox'}).credential_source == 'platform'
    assert service._saved_selection('opensandbox', {}).credential_source == 'platform'


def _opensandbox_config():
    return {
        'enabled': True,
        'backend': 'opensandbox',
        'opensandbox': {'allow_writable_rootfs': True},
        'runtime': {'endpoint': 'ws://box:5410'},
        'admission': SandboxAdmissionPolicy(
            required=True, required_backend='opensandbox', workspace_quota_mb=32, read_only_rootfs=False
        ).model_dump(),
    }


@pytest.mark.parametrize('caps', [{'cpus': 0.5}, {'memory_mb': 512}])
def test_opensandbox_rejects_caps_that_would_change_the_signed_size(caps):
    app = make_app(Mock())
    app.deployment = SimpleNamespace(multi_workspace_enabled=True)
    config = _opensandbox_config()
    config['workspace_limit_caps'] = caps
    app.instance_config = SimpleNamespace(data={'box': config})
    snapshot = CloudSandboxConfigSnapshot(
        instance_uuid=_CONTEXT.instance_uuid,
        revision=17,
        backend='opensandbox',
        enabled=True,
        connection_id='a' * 64,
        memory_mb_per_vcpu=1024,
    )
    app.cloud_sandbox_config_service = SimpleNamespace(get_config=lambda: snapshot)
    service = BoxService(app, client=Mock())
    payload = {'backend': 'opensandbox', 'session_id': 'global'}
    service._billing.bind(payload, snapshot)
    with pytest.raises(BoxValidationError, match='Platform sandbox allocation exceeds'):
        service.build_spec(payload)
    config['workspace_limit_caps'] = {'cpus': 1, 'memory_mb': 1024, 'timeout_sec': 10}
    spec = service.build_spec(payload)
    assert (spec.cpus, spec.memory_mb, spec.timeout_sec) == (1, 1024, 10)
    assert spec.sandbox_config_revision == 17


async def test_opensandbox_forwards_cumulative_metering_after_provider_change():
    generation = 'e' * 32
    row = {
        'backend': 'opensandbox',
        'event_id': f'sbx:{generation}:1',
        'workspace_uuid': _CONTEXT.workspace_uuid,
        'session_id': 'global',
        'session_generation': generation,
        'window_index': 1,
        'cumulative_active_ms': 10000,
        'credential_source': 'platform',
        'sandbox_config_revision': 17,
        'ended_at': '2026-12-15T12:00:00Z',
        'duration_seconds': 9,
    }
    app = make_app(Mock())
    reporter = AsyncMock(return_value={'accepted': 1})
    app.cloud_usage_reporter = SimpleNamespace(report_usage_events=reporter)
    client = Mock()
    client.peek_usage_records = AsyncMock(return_value=[row])
    client.ack_usage_records = AsyncMock(return_value=1)
    billing = SandboxBilling(app, client)
    billing.configure({'name': 'opensandbox', 'sandbox_billing_version': 2})
    assert await billing.flush() == 1
    (event,) = reporter.await_args.args[0]
    assert event['event_id'] == row['event_id'] and event['quantity'] == 9
    assert event['attributes']['session_generation'] == generation
    assert event['attributes']['cumulative_active_ms'] == 10000
    assert event['attributes']['backend'] == 'opensandbox'
    client.ack_usage_records.assert_awaited_once_with([row['event_id']])


@pytest.mark.skipif(os.getenv('LANGBOT_TEST_OPENSANDBOX_BILLING') != '1', reason='requires isolated OpenSandbox')
async def test_live_opensandbox_platform_metering(tmp_path, artifact_store):
    from langbot_plugin.box.opensandbox_backend import OpenSandboxBackend
    from langbot_plugin.box.opensandbox_managed import connection_id
    from langbot.pkg.box.settings import set_backend, get_settings
    from langbot.pkg.box.runner import RunnerBoxService

    config = _opensandbox_config()
    logger = Mock()
    backend = OpenSandboxBackend(logger)
    runtime = BoxRuntime(logger, backends=[backend], data_dir=tmp_path / 'box')
    runtime.init(config)
    client = InProcessBoxRuntimeClient(logger, runtime, namespace_sessions=True)
    client.upsert_sandbox_admission_grant = runtime.upsert_sandbox_admission_grant
    client.revoke_sandbox_admission_grant = runtime.revoke_sandbox_admission_grant
    client.get_backends = runtime.get_backends
    client.peek_usage_records = AsyncMock(side_effect=runtime.peek_usage_records)
    client.ack_usage_records = AsyncMock(side_effect=runtime.ack_usage_records)
    client.finalize_usage = runtime.finalize_usage
    snapshot = CloudSandboxConfigSnapshot(
        instance_uuid=_CONTEXT.instance_uuid,
        revision=17,
        backend='opensandbox',
        enabled=True,
        connection_id=connection_id(backend._connection(), backend.image),
        memory_mb_per_vcpu=1024,
    )
    balance = AsyncMock(return_value=0)
    reporter = AsyncMock(return_value={'accepted': 1})
    provider = SimpleNamespace(get_workspace_entitlement=AsyncMock(return_value=_entitlement_snapshot(managed=False)))
    app = SimpleNamespace(
        logger=logger,
        deployment=SimpleNamespace(multi_workspace_enabled=True),
        instance_config=SimpleNamespace(data={'box': config}),
        directory_projection_service=SimpleNamespace(require_ready=Mock()),
        entitlement_resolver=EntitlementResolver(_CONTEXT.instance_uuid, provider),
        cloud_sandbox_config_service=SimpleNamespace(get_config=lambda: snapshot, get_balance=balance),
        cloud_usage_reporter=SimpleNamespace(report_usage_events=reporter),
    )
    await artifact_store(app, _CONTEXT)
    service = BoxService(app, client=client)
    await service.initialize()
    try:
        await set_backend(
            app, _CONTEXT.workspace_uuid, 'e2b', e2b_config={'api_key': 'test-byo'}, e2b_source='workspace'
        )
        with pytest.raises(BoxAdmissionError, match='Workspace settings'):
            await service.create_session(_CONTEXT, {})
        balance.assert_not_awaited()
        current = await service.get_workspace_backend_settings(_CONTEXT)
        assert current['platform_sandbox']['requires_confirmation']
        assert 'test-byo' not in str(current)
        switched = await service.set_workspace_backend(_CONTEXT, 'opensandbox')
        assert not switched['platform_sandbox'].get('requires_confirmation')
        assert (await get_settings(app, _CONTEXT.workspace_uuid))['e2b']['config']['api_key'] == 'test-byo'
        with pytest.raises(BoxAdmissionError, match='Insufficient'):
            await service.create_session(_CONTEXT, {})
        assert not backend._clients
        balance.return_value = 10000
        runner = RunnerBoxService(service)
        query = SimpleNamespace(_execution_context=_CONTEXT, query_id=1, variables={})
        box = await runner.acquire(_CONTEXT, {'reuse_key': 'global'}, query)
        await runner.bind(_CONTEXT, query, 'test-run', box['id'])
        result = await service.execute_tool({'command': 'echo metered'}, query)
        assert result['stdout'] == 'metered'
        assert len(backend._clients) == 1
        for physical_id in list(runtime._sessions):
            await runtime.delete_session(physical_id)
        assert not backend._clients
        assert await service.flush_cloud_sandbox_usage() == 1
        assert not runtime.peek_usage_records()
        (event,) = reporter.await_args.args[0]
        attrs = event['attributes']
        assert event['quantity'] > 0 and event['metric'] == 'sandbox.compute_seconds'
        assert (attrs['backend'], attrs['cpus'], attrs['memory_mb']) == ('opensandbox', 1, 1024)
        assert (attrs['sandbox_config_revision'], attrs['window_index']) == (17, 0)
        assert event['event_id'] == f'sbx:{attrs["session_generation"]}:0'
        assert (attrs['cumulative_active_ms'] + 999) // 1000 == event['quantity']
        assert 'platform_connection_id' not in attrs and 'api_key' not in attrs
    finally:
        await service.shutdown()
