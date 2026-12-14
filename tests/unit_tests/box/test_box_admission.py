from __future__ import annotations

import datetime as dt
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from langbot_plugin.box.errors import BoxAdmissionError, BoxValidationError
from langbot_plugin.box.models import SandboxAdmissionPolicy

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.box.admission import (
    SandboxAdmissionController,
)
from tests.utils.artifact_store import _artifact_store  # noqa: F401 -- fixture
from langbot.pkg.box.service import BoxService
from langbot.pkg.cloud.box_policy import cloud_box_policy
from langbot.pkg.cloud.entitlements import (
    EntitlementResolver,
    EntitlementSnapshot,
    EntitlementUnavailableError,
)


_UTC = dt.timezone.utc
_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=3,
    entitlement_revision=7,
)


def _snapshot(
    *,
    revision: int = 7,
    managed: bool = True,
    sessions: int = 1,
    expires_at: int = 2_000,
) -> EntitlementSnapshot:
    return EntitlementSnapshot(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        entitlement_revision=revision,
        status='active',
        not_before=1,
        expires_at=expires_at,
        features={'managed_sandbox': managed},
        limits={'managed_sandbox_sessions': sessions},
    )


def _controller(snapshot: EntitlementSnapshot, *, now: float = 1_000.25):
    provider = SimpleNamespace(get_workspace_entitlement=AsyncMock(return_value=snapshot))
    resolver = EntitlementResolver('instance-a', provider)
    client = SimpleNamespace(
        upsert_sandbox_admission_grant=AsyncMock(
            side_effect=lambda grant: {
                'installed': True,
                'workspace_uuid': grant.workspace_uuid,
                'execution_generation': grant.execution_generation,
                'entitlement_revision': grant.entitlement_revision,
                'max_sessions': grant.max_sessions,
                'max_managed_processes': grant.max_managed_processes,
            }
        ),
        revoke_sandbox_admission_grant=AsyncMock(
            side_effect=lambda revocation: {
                'revoked': True,
                'workspace_uuid': revocation.workspace_uuid,
                'entitlement_revision': revocation.entitlement_revision,
            }
        ),
    )
    app = SimpleNamespace(entitlement_resolver=resolver, logger=Mock())
    controller = SandboxAdmissionController(
        app,
        client,
        policy=SandboxAdmissionPolicy(required=True, max_grant_ttl_sec=300),
        wall_time=lambda: now,
    )
    return controller, client, provider


def _cloud_e2b_config():
    return {
        'enabled': True,
        'backend': 'e2b',
        'runtime': {'endpoint': 'ws://box:5410'},
        'admission': SandboxAdmissionPolicy(required=True, required_backend='e2b', workspace_quota_mb=32).model_dump(),
    }


def test_cloud_admission_policy_requires_positive_workspace_quota():
    config = _cloud_e2b_config()
    assert cloud_box_policy(config).workspace_quota_mb == 32
    config['admission']['workspace_quota_mb'] = 0
    with pytest.raises(BoxAdmissionError, match='workspace_quota_mb must be a positive integer'):
        cloud_box_policy(config)


@pytest.mark.asyncio
@pytest.mark.parametrize('units', [4, 8])
async def test_scoped_unit_entitlement_installs_numeric_grant(units):
    snapshot = _snapshot().model_copy(update={'limits': {'sandbox.units.max': units, 'sandbox.scope.custom': 1}})
    controller, _, _ = _controller(snapshot)
    grant = await controller.require(_CONTEXT)
    assert (grant.max_sessions, grant.max_units, grant.custom_scope) == (16, units, True)


@pytest.mark.asyncio
async def test_active_generic_entitlement_installs_short_lived_numeric_grant():
    controller, client, provider = _controller(_snapshot())

    grant = await controller.require(_CONTEXT)

    assert grant.instance_uuid == _CONTEXT.instance_uuid
    assert grant.workspace_uuid == _CONTEXT.workspace_uuid
    assert grant.execution_generation == _CONTEXT.placement_generation
    assert grant.entitlement_revision == 7
    assert (grant.max_sessions, grant.max_units, grant.custom_scope) == (16, 1, False)
    assert grant.max_managed_processes == 0
    assert grant.expires_at == dt.datetime.fromtimestamp(1_300, tz=_UTC)
    assert (grant.expires_at - dt.datetime.fromtimestamp(1_000.25, tz=_UTC)).total_seconds() < 300
    provider.get_workspace_entitlement.assert_awaited_once_with('workspace-a')
    client.upsert_sandbox_admission_grant.assert_awaited_once_with(grant)
    client.revoke_sandbox_admission_grant.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'snapshot',
    [
        _snapshot(managed=False),
        _snapshot(sessions=0),
        _snapshot(sessions=2),
    ],
)
async def test_non_eligible_entitlement_revokes_and_fails_closed(snapshot):
    controller, client, _provider = _controller(snapshot)

    with pytest.raises(EntitlementUnavailableError):
        await controller.require(_CONTEXT)

    client.upsert_sandbox_admission_grant.assert_not_awaited()
    revocation = client.revoke_sandbox_admission_grant.await_args.args[0]
    assert revocation.entitlement_revision == snapshot.entitlement_revision


@pytest.mark.asyncio
async def test_transient_entitlement_failure_does_not_tombstone_valid_revision():
    controller, client, provider = _controller(_snapshot())
    await controller.require(_CONTEXT)
    provider.get_workspace_entitlement.side_effect = RuntimeError('control plane unavailable')

    with pytest.raises(RuntimeError, match='control plane unavailable'):
        await controller.require(_CONTEXT)

    client.revoke_sandbox_admission_grant.assert_not_awaited()

    provider.get_workspace_entitlement.side_effect = None
    provider.get_workspace_entitlement.return_value = _snapshot()
    recovered = await controller.require(_CONTEXT)
    assert recovered.entitlement_revision == 7


@pytest.mark.asyncio
async def test_runtime_receipt_mismatch_is_revoked_and_never_admitted():
    controller, client, _provider = _controller(_snapshot())
    client.upsert_sandbox_admission_grant.return_value = {'installed': True, 'workspace_uuid': 'other'}
    client.upsert_sandbox_admission_grant.side_effect = None

    with pytest.raises(Exception, match='invalid sandbox admission receipt'):
        await controller.require(_CONTEXT)

    client.revoke_sandbox_admission_grant.assert_not_awaited()


@pytest.mark.asyncio
async def test_authoritative_cancelled_revision_is_revoked():
    cancelled = _snapshot(revision=8).model_copy(update={'status': 'cancelled'})
    controller, client, _provider = _controller(cancelled)

    with pytest.raises(EntitlementUnavailableError, match='not active'):
        await controller.require(_CONTEXT)

    revocation = client.revoke_sandbox_admission_grant.await_args.args[0]
    assert revocation.entitlement_revision == 8


@pytest.mark.asyncio
async def test_cloud_box_readiness_failure_aborts_service_initialization():
    box_config = {
        'enabled': True,
        'backend': 'nsjail',
        'runtime': {'endpoint': 'ws://box:5410'},
        'admission': {
            'required': True,
            'logical_session_id': 'global',
            'required_backend': 'nsjail',
            'max_sessions': 1,
            'max_managed_processes': 0,
            'max_grant_ttl_sec': 300,
            'workspace_quota_mb': 32,
        },
    }
    client = SimpleNamespace(
        initialize=AsyncMock(),
        get_backend_info=AsyncMock(return_value={'name': 'docker', 'available': True}),
        upload_file=AsyncMock(),
        download_file=AsyncMock(),
        prepare_artifact=AsyncMock(),
        cleanup_run_files=AsyncMock(),
    )
    app = SimpleNamespace(
        logger=Mock(),
        deployment=SimpleNamespace(multi_workspace_enabled=True),
        entitlement_resolver=Mock(),
        workspace_service=SimpleNamespace(instance_uuid='instance-a'),
        instance_config=SimpleNamespace(data={'box': box_config}),
    )
    service = BoxService(app, client=client)

    with pytest.raises(Exception, match='nsjail isolation readiness failed'):
        await service.initialize()

    assert service.available is False


def test_verified_cloud_deployment_accepts_e2b_and_requires_matching_backend():
    from langbot.pkg.cloud.bootstrap import CloudBootstrapError
    from tests.unit_tests.cloud.test_bootstrap import _Provider, _cloud_config

    config = _cloud_config()
    config['box'] = _cloud_e2b_config()
    deployment = _Provider().bootstrap(instance_uuid='instance-a', instance_config=config)
    deployment.validate_instance_config(config)
    config['box']['backend'] = 'nsjail'
    with pytest.raises(CloudBootstrapError, match='box.backend=e2b'):
        deployment.validate_instance_config(config)
    config['box']['admission']['required_backend'] = 'docker'
    with pytest.raises(CloudBootstrapError, match='grant-enforced'):
        deployment.validate_instance_config(config)


@pytest.mark.asyncio
async def test_cloud_box_readiness_accepts_e2b_and_rejects_mismatch():
    box_config = {
        'enabled': True,
        'backend': 'e2b',
        'runtime': {'endpoint': 'ws://box:5410'},
        'e2b': {
            'api_url': 'http://cubesandbox.internal:3000',
            'sandbox_url': 'http://cubesandbox.internal:80',
            'api_key': 'e2b_secret',
            'template': 'base',
        },
        'admission': {
            'required': True,
            'logical_session_id': 'global',
            'required_backend': 'e2b',
            'max_sessions': 1,
            'max_managed_processes': 0,
            'max_grant_ttl_sec': 300,
            'workspace_quota_mb': 32,
        },
    }

    def _make_service(backend_info: dict) -> BoxService:
        client = SimpleNamespace(
            initialize=AsyncMock(),
            get_backend_info=AsyncMock(return_value=backend_info),
            set_max_sessions=AsyncMock(),
            upload_file=AsyncMock(),
            download_file=AsyncMock(),
            prepare_artifact=AsyncMock(),
            cleanup_run_files=AsyncMock(),
        )
        app = SimpleNamespace(
            logger=Mock(),
            deployment=SimpleNamespace(multi_workspace_enabled=True),
            entitlement_resolver=Mock(),
            workspace_service=SimpleNamespace(instance_uuid='instance-a'),
            instance_config=SimpleNamespace(data={'box': box_config}),
        )
        return BoxService(app, client=client)

    ok_service = _make_service({'name': 'e2b', 'available': True, 'readiness': {'mode': 'grant_enforced'}})
    await ok_service.initialize()
    assert ok_service.available is True

    for readiness in (None, {'mode': 'standard'}):
        unverified = _make_service({'name': 'e2b', 'available': True, 'readiness': readiness})
        with pytest.raises(BoxValidationError, match='isolation readiness failed'):
            await unverified.initialize()

    bad_service = _make_service({'name': 'docker', 'available': True})
    with pytest.raises(Exception, match='e2b isolation readiness failed'):
        await bad_service.initialize()
    assert bad_service.available is False


@pytest.mark.asyncio
async def test_cloud_managed_e2b_redacts_deployment_endpoints(monkeypatch):
    box_config = {
        'enabled': True,
        'backend': 'e2b',
        'runtime': {'endpoint': 'ws://box:5410'},
        'e2b': {
            'api_url': 'http://cubesandbox.internal:3000',
            'sandbox_url': 'http://cubesandbox.internal:80',
            'api_key': 'e2b_secret',
            'template': 'base',
        },
        'admission': {
            'required': True,
            'logical_session_id': 'global',
            'required_backend': 'e2b',
            'max_sessions': 1,
            'max_managed_processes': 0,
            'max_grant_ttl_sec': 300,
            'workspace_quota_mb': 32,
        },
    }
    client = SimpleNamespace(
        create_session=AsyncMock(),
        initialize=AsyncMock(),
        get_backend_info=AsyncMock(
            return_value={'name': 'e2b', 'available': True, 'readiness': {'mode': 'grant_enforced'}}
        ),
        get_backends=AsyncMock(
            return_value=[
                {'name': 'e2b', 'available': True, 'managed_processes': False},
                {'name': 'docker', 'available': True, 'managed_processes': True},
            ]
        ),
        get_status=AsyncMock(return_value={'session_ttl_sec': 1800}),
        set_max_sessions=AsyncMock(),
        upload_file=AsyncMock(),
        download_file=AsyncMock(),
        prepare_artifact=AsyncMock(),
        cleanup_run_files=AsyncMock(),
    )
    app = SimpleNamespace(
        logger=Mock(),
        deployment=SimpleNamespace(multi_workspace_enabled=True),
        entitlement_resolver=Mock(),
        workspace_service=SimpleNamespace(
            instance_uuid='instance-a',
            ensure_workspace_access=AsyncMock(),
        ),
        instance_config=SimpleNamespace(data={'box': box_config}),
    )
    service = BoxService(app, client=client)
    await service.initialize()

    monkeypatch.setattr(
        'langbot.pkg.box.settings.get_settings',
        AsyncMock(return_value={'backend': None, 'e2b': None, 'limits': None}),
    )
    monkeypatch.setattr(service, '_validated_execution_context', AsyncMock(return_value=_CONTEXT))

    settings = await service.get_workspace_backend_settings(_CONTEXT)
    assert settings['e2b'] == {
        'api_url': '',
        'sandbox_url': '',
        'template': '',
        'api_key_configured': False,
        'source': 'deployment',
    }
    assert settings['e2b_configurable'] is True
    by_name = {item['name']: item for item in settings['backends']}
    assert by_name['e2b']['available'] is True
    assert by_name['docker']['available'] is False
    assert by_name['docker']['reason'] == 'policy_restricted'

    # Workspace user can supply their own E2B credentials without inheriting deployment credentials.
    custom = await service._prepare_e2b_config(
        _CONTEXT,
        {
            'api_url': 'https://api.e2b.example',
            'sandbox_url': 'https://sandbox.e2b.example',
            'api_key': 'e2b_user_key',
            'template': 'base',
        },
    )
    assert custom.api_url == 'https://api.e2b.example'
    assert custom.api_key == 'e2b_user_key'

    # Omitting or leaving URLs/template blank fills official E2B defaults without inheriting deployment api_key.
    omitted_defaults = await service._prepare_e2b_config(_CONTEXT, {'api_key': 'e2b_user_key'})
    assert omitted_defaults.api_url == 'https://api.e2b.app'
    assert omitted_defaults.sandbox_url == 'https://sandbox.e2b.app'
    assert omitted_defaults.template == 'base'
    blank_defaults = await service._prepare_e2b_config(
        _CONTEXT,
        {'api_url': '', 'sandbox_url': '  ', 'api_key': 'e2b_user_key', 'template': ''},
    )
    assert blank_defaults.api_url == 'https://api.e2b.app'
    assert blank_defaults.sandbox_url == 'https://sandbox.e2b.app'
    assert blank_defaults.template == 'base'

    # Omitting api_key must fail rather than silently inheriting platform deployment api_key.
    with pytest.raises(Exception, match='API key'):
        await service._prepare_e2b_config(
            _CONTEXT,
            {
                'api_url': 'https://api.e2b.example',
                'sandbox_url': 'https://sandbox.e2b.example',
                'template': 'base',
            },
        )

    # Loopback, link-local, private RFC1918, and cluster-internal endpoints are blocked in Cloud mode.
    for bad_url in (
        'https://127.0.0.1:3000',
        'https://localhost:3000',
        'https://169.254.169.254',
        'https://10.0.0.5:3000',
        'https://172.16.0.10:3000',
        'https://192.168.122.40:3000',
        'https://cubesandbox.internal:3000',
        'https://box.default.svc.cluster.local:3000',
        'https://redis:6379',
        'https://printer.local',
        'https://box.default.svc',
        'https://[::1]',
        'https://[fe80::1]',
        'https://224.0.0.1',
        'https://240.0.0.1',
    ):
        with pytest.raises(Exception, match='local, private, or cluster-internal'):
            await service._prepare_e2b_config(
                _CONTEXT,
                {
                    'api_url': bad_url,
                    'sandbox_url': 'https://sandbox.e2b.example',
                    'api_key': 'e2b_user_key',
                    'template': 'base',
                },
            )

    private = custom.model_dump()
    for field in ('api_url', 'sandbox_url'):
        for url in ('http://public.example.com', 'https://10.0.0.1'):
            dirty = {**private, field: url}
            with pytest.raises(BoxValidationError):
                await service._prepare_e2b_config(_CONTEXT, dirty)
            monkeypatch.setattr(
                'langbot.pkg.box.settings.get_settings',
                AsyncMock(
                    return_value={
                        'backend': 'e2b',
                        'e2b': {'config': dirty, 'revision': 'old'},
                        'limits': None,
                    }
                ),
            )
            client.get_backends.reset_mock()
            with pytest.raises(BoxValidationError):
                await service.get_workspace_backend_settings(_CONTEXT, validate_e2b_template=True)
            client.get_backends.assert_not_awaited()
            with pytest.raises(BoxValidationError):
                await service.create_session(_CONTEXT, {})
            client.create_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_cloud_e2b_grant_rotation_and_runner_binding(monkeypatch, tmp_path, artifact_store):
    from langbot_plugin.box import e2b_backend
    from langbot_plugin.box.errors import BoxError, BoxSessionConflictError, BoxSessionNotFoundError
    from langbot_plugin.box.models import BoxExecutionResult, BoxExecutionStatus
    from langbot_plugin.box.runtime import BoxRuntime

    from langbot.pkg.box.runner import RunnerBoxService
    from tests.utils.box import InProcessBoxRuntimeClient

    monkeypatch.delenv('E2B_API_KEY', raising=False)
    monkeypatch.setattr(e2b_backend, '_check_e2b_available', lambda: True)
    config = _cloud_e2b_config()
    logger = Mock()
    deployment_backend = e2b_backend.E2BSandboxBackend(logger)
    runtime = BoxRuntime(logger, backends=[deployment_backend], data_dir=tmp_path / 'box')
    runtime.init(config)
    client = InProcessBoxRuntimeClient(logger, runtime, namespace_sessions=True)
    client.upsert_sandbox_admission_grant = runtime.upsert_sandbox_admission_grant
    client.revoke_sandbox_admission_grant = runtime.revoke_sandbox_admission_grant
    client.get_backends = runtime.get_backends
    provider = SimpleNamespace(
        get_workspace_entitlement=AsyncMock(return_value=_snapshot(managed=False, sessions=0, expires_at=4_000_000_000))
    )
    app = SimpleNamespace(
        logger=logger,
        deployment=SimpleNamespace(multi_workspace_enabled=True),
        instance_config=SimpleNamespace(data={'box': config}),
        directory_projection_service=SimpleNamespace(require_ready=Mock()),
        entitlement_resolver=EntitlementResolver(_CONTEXT.instance_uuid, provider),
    )
    await artifact_store(app, _CONTEXT)
    service = BoxService(app, client=client)
    await service.initialize()
    action = service._action_context(_CONTEXT)
    remote = SimpleNamespace(
        create=AsyncMock(side_effect=[SimpleNamespace(sandbox_id=name) for name in ('first', 'second', 'managed')]),
        kill=AsyncMock(),
    )
    checked_accounts = []

    async def confirm_delete(client, request, **kwargs):
        # Rotation must verify disappearance using the original account and marker.
        assert request.method == 'GET' and request.url.path == '/v2/sandboxes'
        assert request.headers['X-API-Key'] == remote.kill.await_args.kwargs['api_key']
        checked_accounts.append(request.headers['X-API-Key'])
        marker = remote.create.await_args.kwargs['metadata']['langbot-managed-owner']
        assert request.url.params['metadata'] == f'langbot-managed-owner={marker}'
        return httpx.Response(200, json=[], request=request)

    monkeypatch.setattr(httpx.AsyncClient, 'send', confirm_delete)
    monkeypatch.setattr(e2b_backend, '_AsyncSandbox', remote)
    monkeypatch.setattr(
        e2b_backend.E2BSandboxBackend, 'inspect_template', AsyncMock(return_value={'name': 'e2b', 'available': True})
    )
    monkeypatch.setattr(e2b_backend.E2BSandboxBackend, 'check_workspace_quota', AsyncMock())

    async def exec_remote(backend, session, spec):
        return BoxExecutionResult(
            session_id=spec.session_id,
            backend_name=backend.name,
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            stdout=session.backend_session_id,
            stderr='',
            duration_ms=1,
        )

    monkeypatch.setattr(e2b_backend.E2BSandboxBackend, 'exec', exec_remote)
    runner = RunnerBoxService(service)
    query = SimpleNamespace(_execution_context=_CONTEXT, query_id=1, variables={})
    draft = {'api_url': 'https://api.example.com', 'sandbox_url': 'https://sandbox.example.com', 'api_key': 'key-a'}
    try:
        with pytest.raises(EntitlementUnavailableError):
            await service.get_status(_CONTEXT)
        assert runtime._admission_revisions == {}
        settings = await service.set_workspace_backend(_CONTEXT, 'e2b', e2b_draft=draft)
        assert settings['e2b']['api_key_configured'] is True
        assert await service.require_workspace_sandbox(_CONTEXT) == _CONTEXT
        grant = await runtime.require_sandbox_admission(action)
        assert grant.entitlement_revision == 7
        assert (grant.max_sessions, grant.max_units, grant.custom_scope) == (16, 1, False)

        selection = await service.resolve_workspace_selection(_CONTEXT)
        query._sandbox_backend = selection['backend']
        query._sandbox_e2b_config = selection['e2b']
        query._sandbox_limits = selection['limits']
        box = await runner.acquire(_CONTEXT, {'reuse_key': 'global'}, query)
        assert box['id'] == 'global'
        assert (await runner.bind(_CONTEXT, query, 'run-1', 'global'))['box_id'] == 'global'
        execution = await service.execute_tool({'command': 'true'}, query)
        assert execution['stdout'] == 'first'
        assert remote.create.await_args.kwargs['api_key'] == 'key-a'
        # BYO sandboxes keep the instance's default Box profile, which allows network access.
        assert remote.create.await_args.kwargs['allow_internet_access'] is True

        from langbot.pkg.box.assistant import AssistantSandbox
        from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext

        request = RequestContext(
            instance_uuid=_CONTEXT.instance_uuid,
            placement_generation=3,
            request_id='assistant-run',
            auth_type='user-token',
            principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='assistant-user'),
            workspace=WorkspaceContext(_CONTEXT.workspace_uuid, 'member', 'owner', frozenset()),
        )
        assistant = AssistantSandbox(service)
        assistant_query = await assistant._open(request)
        assert assistant_query._box_binding.session_id == 'global'
        assert assistant_query._box_binding.session_generation == query._box_binding.session_generation
        assert (await service.execute_tool({'command': 'true'}, assistant_query))['stdout'] == 'first'
        assert remote.create.await_count == 1
        remote.kill.assert_not_awaited()
        assert runtime.peek_usage_records() == []

        await service.set_workspace_backend(_CONTEXT, 'e2b', e2b_draft={**draft, 'api_key': 'key-b'})
        with pytest.raises(BoxSessionConflictError):
            await assistant._open(request)
        remote.kill.assert_not_awaited()
        with pytest.raises(BoxSessionConflictError):
            await service.execute_tool({'command': 'true'}, query)
        remote.kill.side_effect = ConnectionError('cleanup unavailable')
        with pytest.raises(BoxError, match='Failed to clean up'):
            await service.create_session(_CONTEXT, {})
        assert remote.create.await_count == 1
        remote.kill.side_effect = None
        second = await service.create_session(_CONTEXT, {})
        assert second['session_generation'] != query._box_binding.session_generation
        assert remote.kill.await_args.kwargs == {'sandbox_id': 'first', **draft}
        assert remote.create.await_args.kwargs['api_key'] == 'key-b'
        with pytest.raises(BoxSessionNotFoundError):
            await service.execute_tool({'command': 'true'}, query)

        provider.get_workspace_entitlement.return_value = _snapshot(revision=8, expires_at=4_000_000_000)
        monkeypatch.setenv('E2B_API_KEY', 'managed-key')
        await deployment_backend.initialize()
        await service.reset_workspace_backend(_CONTEXT)
        managed = await service.create_session(_CONTEXT, {})
        assert managed['session_generation'] != second['session_generation']
        assert remote.create.await_args.kwargs['api_key'] == 'managed-key'
        # Platform-managed sandboxes stay offline.
        assert remote.create.await_args.kwargs['allow_internet_access'] is False
        assert remote.kill.await_args.kwargs['api_key'] == 'key-b'
        assert remote.kill.await_args.kwargs['sandbox_id'] == 'second'
        assert remote.create.await_count == 3

        # A fresh Core still revokes the Runtime's previously installed grant on downgrade.
        provider.get_workspace_entitlement.return_value = _snapshot(
            revision=9, managed=False, sessions=0, expires_at=4_000_000_000
        )
        next_core = BoxService(app, client=client)
        next_core._available = True
        with pytest.raises(EntitlementUnavailableError):
            await next_core.get_status(_CONTEXT)
        assert runtime.get_sessions_for_workspace(action) == []
        assert remote.kill.await_args.kwargs['sandbox_id'] == 'managed'
        assert checked_accounts == ['key-a', 'key-b', 'managed-key']
        with pytest.raises(BoxAdmissionError):
            await runtime.require_sandbox_admission(action)
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_cloud_e2b_without_deployment_key_rejects_managed_workspace_without_byo(monkeypatch):
    box_config = {
        'enabled': True,
        'backend': 'e2b',
        'runtime': {'endpoint': 'ws://box:5410'},
        'admission': {
            'required': True,
            'logical_session_id': 'global',
            'required_backend': 'e2b',
            'max_sessions': 1,
            'max_managed_processes': 0,
            'max_grant_ttl_sec': 300,
            'workspace_quota_mb': 32,
        },
    }
    client = SimpleNamespace(
        initialize=AsyncMock(),
        get_backend_info=AsyncMock(
            return_value={'name': 'e2b', 'available': True, 'readiness': {'mode': 'grant_enforced'}}
        ),
        set_max_sessions=AsyncMock(),
        upsert_sandbox_admission_grant=AsyncMock(
            return_value={
                'installed': True,
                'workspace_uuid': _CONTEXT.workspace_uuid,
                'execution_generation': _CONTEXT.placement_generation,
                'entitlement_revision': 3,
                'max_sessions': 1,
                'max_managed_processes': 0,
            }
        ),
        upload_file=AsyncMock(),
        download_file=AsyncMock(),
        prepare_artifact=AsyncMock(),
        cleanup_run_files=AsyncMock(),
    )
    monkeypatch.delenv('E2B_API_KEY', raising=False)
    paid_snapshot = _snapshot(revision=3, managed=True, sessions=1, expires_at=int(time.time()) + 3600)
    resolver = SimpleNamespace(
        instance_uuid='instance-a',
        resolve=AsyncMock(return_value=paid_snapshot),
    )
    app = SimpleNamespace(
        logger=Mock(),
        deployment=SimpleNamespace(multi_workspace_enabled=True),
        entitlement_resolver=resolver,
        workspace_service=SimpleNamespace(instance_uuid='instance-a'),
        instance_config=SimpleNamespace(data={'box': box_config}),
    )
    service = BoxService(app, client=client)
    await service.initialize()
    monkeypatch.setattr(service, '_validated_execution_context', AsyncMock(return_value=_CONTEXT))
    monkeypatch.setattr(
        'langbot.pkg.box.settings.get_settings',
        AsyncMock(return_value={'backend': None, 'e2b': None, 'limits': None}),
    )

    with pytest.raises(BoxAdmissionError, match='Configure workspace E2B'):
        await service.get_status(_CONTEXT)
    client.upsert_sandbox_admission_grant.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_cloud_e2b_readiness_without_deployment_api_key(monkeypatch):
    from langbot_plugin.box.e2b_backend import E2BSandboxBackend
    from langbot_plugin.box.runtime import BoxRuntime

    monkeypatch.delenv('E2B_API_KEY', raising=False)
    monkeypatch.delenv('E2B_API_URL', raising=False)
    monkeypatch.setattr('langbot_plugin.box.e2b_backend._check_e2b_available', lambda: True)

    runtime = BoxRuntime(
        logger=Mock(),
        backends=[E2BSandboxBackend(Mock())],
    )
    runtime.init(
        {
            'backend': 'e2b',
            'admission': {
                'required': True,
                'logical_session_id': 'global',
                'required_backend': 'e2b',
                'max_sessions': 1,
                'max_managed_processes': 0,
                'max_grant_ttl_sec': 300,
                'workspace_quota_mb': 32,
            },
        }
    )

    readiness = await runtime.get_readiness(force=True)
    assert readiness['ready'] is True
    assert readiness['checks']['sdk_available'] is True
    assert 'workspace_mount' not in readiness['checks']
    assert readiness['backend']['name'] == 'e2b'
    assert readiness['backend']['available'] is True
    assert readiness['backend']['details']['credentials_configured'] is False

    info = await runtime.get_backend_info()
    assert info['name'] == 'e2b'
    assert info['available'] is True

    monkeypatch.setattr('langbot_plugin.box.e2b_backend._check_e2b_available', lambda: False)
    runtime._backend = None
    not_ready = await runtime.get_readiness(force=True)
    assert not_ready['ready'] is False


@pytest.mark.asyncio
async def test_runtime_cloud_e2b_probes_workspace_config(monkeypatch):
    from langbot_plugin.box.e2b_backend import E2BSandboxBackend
    from langbot_plugin.box.models import E2BConnectionConfig
    from langbot_plugin.box.runtime import BoxRuntime

    monkeypatch.delenv('E2B_API_KEY', raising=False)
    monkeypatch.setattr('langbot_plugin.box.e2b_backend._check_e2b_available', lambda: True)

    calls: list[tuple[str | None, bool]] = []

    async def fake_inspect_template(self, *, validate: bool = False):
        calls.append((self._api_url, validate))
        if not self._api_key:
            return {'name': 'e2b', 'available': False, 'reason': 'missing_credentials'}
        return {'name': 'e2b', 'available': True, 'reason': None, 'managed_processes': False}

    monkeypatch.setattr(E2BSandboxBackend, 'inspect_template', fake_inspect_template)

    runtime = BoxRuntime(
        logger=Mock(),
        backends=[E2BSandboxBackend(Mock())],
    )
    runtime.init(
        {
            'backend': 'e2b',
            'admission': {
                'required': True,
                'logical_session_id': 'global',
                'required_backend': 'e2b',
                'max_sessions': 1,
                'max_managed_processes': 0,
                'max_grant_ttl_sec': 300,
                'workspace_quota_mb': 32,
            },
        }
    )

    user_cfg = E2BConnectionConfig(
        api_url='https://api.e2b.example',
        sandbox_url='https://sandbox.e2b.example',
        api_key='e2b_user_key',
        template='base',
    )
    items = await runtime.get_backends(refresh=True, e2b_config=user_cfg)
    e2b_item = next(item for item in items if item['name'] == 'e2b')
    assert e2b_item['available'] is True
    assert calls == [('https://api.e2b.example', False)]
    calls.clear()

    validated = await runtime.get_backends(refresh=True, e2b_config=user_cfg, validate_e2b_template=True)
    e2b_validated = next(item for item in validated if item['name'] == 'e2b')
    assert e2b_validated['available'] is True
    assert calls == [('https://api.e2b.example', True)]
    calls.clear()
    monkeypatch.setenv('E2B_API_KEY', 'test-managed-key')
    items = await runtime.get_backends(refresh=True, validate_e2b_template=True)
    assert next(item for item in items if item['name'] == 'e2b')['available'] is False
    assert calls == []
