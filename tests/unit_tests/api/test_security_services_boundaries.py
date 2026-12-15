from __future__ import annotations

import datetime
import hashlib
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import sqlalchemy
from pydantic import ValidationError

from langbot.pkg.api.http.authz import Permission
from langbot.pkg.api.http.context import (
    ExecutionContext,
    PrincipalContext,
    PrincipalType,
    RequestContext,
    WorkspaceContext,
)
from langbot.pkg.api.http.service import apikey, totp
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.knowledge import KnowledgeService
from langbot.pkg.api.http.service.mcp import MCPService
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.api.http.service.secrets import (
    contains_secret_placeholder,
    redact_secrets,
    restore_secret_placeholders,
)
from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.api.http.service.workspace_limits import (
    ensure_processor_capacity,
    entitlement_limitation,
    workspace_limits,
)
from langbot.pkg.cloud.entitlements import EntitlementSnapshot, EntitlementUnavailableError
from langbot.pkg.entity.persistence.apikey import ApiKey
from langbot.pkg.entity.persistence.totp import TotpCredential, TotpRecoveryCode

NOW = datetime.datetime(2026, 1, 1)
# RFC 4226 Appendix D secret, Base32-encoded and independently wrapped for test key version 2.
CIPHERTEXT = (
    'gAAAAAAAAABaAAECAwQFBgcICQoLDA0ODw6ugbITZ1-UygvVdNILv7tTYQPQopJ3b1YjcDY0DuOM-'
    'NXflYNMRmfVXjWeb6VVV_OjnBPBlmzDpA_09B9LkSCg_fKelKFXeQP6nzrPVC-Z'
)


@pytest.fixture
def factor(monkeypatch):
    config = SimpleNamespace(data={'system': {'jwt': {'secret': 'fixture-only'}}})
    service = totp.TotpService(SimpleNamespace(instance_config=config))
    credential = TotpCredential(
        uuid='credential-a',
        account_uuid='account-a',
        secret_ciphertext=CIPHERTEXT,
        key_version=2,
        algorithm='SHA1',
        digits=6,
        period=30,
        confirmed_at=NOW,
    )
    monkeypatch.setattr(service, 'get_credential', AsyncMock(return_value=credential))
    monkeypatch.setattr(totp, 'time', SimpleNamespace(time=lambda: 90))
    monkeypatch.setattr(totp, '_utc_now_naive', lambda: NOW)
    return service, credential


def _session_for(service, monkeypatch):
    session = MagicMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))
    session.begin.return_value = nullcontext()
    monkeypatch.setattr(service, '_session_factory', lambda: lambda: nullcontext(session))
    return session


@pytest.mark.parametrize(
    ('code', 'last_used', 'accepted'),
    [
        ('287082', None, False),  # RFC counter 1, two steps behind
        ('359152', None, True),
        ('969429', 2, True),
        ('338314', 3, True),
        ('254676', None, False),  # RFC counter 5, two steps ahead
        ('969429', 3, False),
        ('359152', 3, False),
        ('', None, False),
        ('69429', None, False),
        ('A69429', None, False),
    ],
)
async def test_totp_drift_window_and_replay_floor(factor, code, last_used, accepted):
    service, credential = factor
    credential.last_used_counter = last_used
    if accepted:
        assert await service.verify_code('account-a', code, consume_counter=False) is True
    else:
        with pytest.raises(totp.TotpInvalidCodeError):
            await service.verify_code('account-a', code, consume_counter=False)


async def test_totp_window_advances_at_the_period_boundary(factor, monkeypatch):
    service, _ = factor
    monkeypatch.setattr(totp.time, 'time', lambda: 89.999)
    with pytest.raises(totp.TotpInvalidCodeError):
        await service.verify_code('account-a', '338314', consume_counter=False)
    monkeypatch.setattr(totp.time, 'time', lambda: 90.0)
    assert await service.verify_code('account-a', '338314', consume_counter=False) is True


async def test_totp_stores_the_matched_counter(factor, monkeypatch):
    service, _ = factor
    session = _session_for(service, monkeypatch)
    assert await service.verify_code('account-a', '338314') is True
    update = session.execute.await_args.args[0]
    assert update.compile().params['last_used_counter'] == 4
    assert update.whereclause.compare(
        sqlalchemy.and_(
            TotpCredential.uuid == 'credential-a',
            TotpCredential.disabled_at.is_(None),
            sqlalchemy.or_(TotpCredential.last_used_counter.is_(None), TotpCredential.last_used_counter < 4),
        )
    )


@pytest.mark.parametrize(('fault', 'message'), [('version', 'cannot be decrypted'), ('base32', 'not valid base32')])
async def test_unreadable_totp_secret_is_a_domain_error(factor, monkeypatch, fault, message):
    service, credential = factor
    if fault == 'version':
        credential.key_version = 1
    else:
        monkeypatch.setattr(service, '_decrypt_secret', lambda *_: b'!bad-base32!')
    with pytest.raises(totp.TotpError, match=message):
        await service.verify_code('account-a', '969429', allow_recovery=True)


async def test_enrollment_lookup_excludes_retired_and_other_accounts(monkeypatch):
    service = totp.TotpService(SimpleNamespace())
    session = _session_for(service, monkeypatch)
    session.scalar = AsyncMock(return_value=None)
    assert await service.is_enrolled('account-a') is False
    assert session.scalar.await_args.args[0].whereclause.compare(
        sqlalchemy.and_(TotpCredential.account_uuid == 'account-a', TotpCredential.disabled_at.is_(None))
    )
    with pytest.raises(totp.TotpNotEnrolledError):
        await service.confirm_enrollment('account-a', '969429')


async def test_first_enrollment_persists_wrapped_secret_and_returns_pending_qr(factor, monkeypatch):
    service, _ = factor
    session = _session_for(service, monkeypatch)
    monkeypatch.setattr(service, 'get_credential', AsyncMock(return_value=None))
    secret = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'
    monkeypatch.setattr(totp, '_generate_totp_secret', lambda: secret)
    enrollment = await service.begin_enrollment('account-a', 'a@example.org')
    row = session.add.call_args.args[0]
    assert row.account_uuid == 'account-a'
    assert row.uuid == enrollment.uuid
    assert row.confirmed_at is None
    assert (row.algorithm, row.digits, row.period) == ('SHA1', 6, 30)
    assert service._decrypt_secret(row.secret_ciphertext, row.key_version) == secret.encode()
    assert enrollment.qr_code_data_url.startswith('data:image/png;base64,iVBORw0KGgo')


async def test_pending_factor_can_be_rescanned_but_cannot_authenticate_or_disable(factor, monkeypatch):
    service, credential = factor
    credential.confirmed_at = None
    render = Mock(return_value='data:image/png;base64,fixture')
    monkeypatch.setattr(totp, 'render_totp_qr_data_url', render)
    enrolled = await service.begin_enrollment('account-a', 'a@example.org')
    assert enrolled == totp.TotpEnrollment('credential-a', 'data:image/png;base64,fixture', 'SHA1', 6, 30)
    render.assert_called_once_with(
        'otpauth://totp/a%40example.org?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'
        '&issuer=LangBot&algorithm=SHA1&digits=6&period=30'
    )
    with pytest.raises(totp.TotpNotEnrolledError):
        await service.verify_code('account-a', '969429', consume_counter=False)
    with pytest.raises(totp.TotpNotEnrolledError):
        await service.disable('account-a', code='969429')


async def test_confirmation_activates_only_pending_factor_and_returns_backup_codes(factor, monkeypatch):
    service, credential = factor
    credential.confirmed_at = None
    session = _session_for(service, monkeypatch)
    codes = ['ABCDE-FGHJK-LMNPQ-RSTUV']
    monkeypatch.setattr(totp, '_generate_recovery_codes', lambda: codes.copy())
    monkeypatch.setattr(totp, 'secrets', SimpleNamespace(token_hex=lambda size: '01' * size))
    confirmed = await service.confirm_enrollment('account-a', '359152')
    update = session.execute.await_args.args[0]
    assert update.whereclause.compare(
        sqlalchemy.and_(
            TotpCredential.uuid == 'credential-a',
            TotpCredential.confirmed_at.is_(None),
            TotpCredential.disabled_at.is_(None),
        )
    )
    params = update.compile().params
    assert (params['confirmed_at'], params['last_used_at'], params['last_used_counter']) == (NOW, NOW, 2)
    assert confirmed.codes == codes
    stored = session.add.call_args.args[0]
    assert (stored.account_uuid, stored.salt, stored.iterations) == ('account-a', '01' * 16, 600_000)
    assert stored.digest == '20cc30aae268a0eff92e7e889440c073d8ce3103160f0481e0de9ea057885e56'


async def test_enabled_factor_rejects_reenrollment_and_requires_proof_to_disable(factor):
    service, _ = factor
    with pytest.raises(totp.TotpAlreadyEnrolledError):
        await service.begin_enrollment('account-a', 'a@example.org', rotate=True)
    with pytest.raises(totp.TotpAlreadyEnrolledError):
        await service.confirm_enrollment('account-a', '969429')
    with pytest.raises(totp.TotpInvalidCodeError):
        await service.disable('account-a')
    with pytest.raises(totp.TotpInvalidCodeError):
        await service.disable('account-a', code='287082')


async def test_disable_retires_factor_and_removes_only_account_recovery_codes(factor, monkeypatch):
    service, _ = factor
    session = _session_for(service, monkeypatch)
    verify = AsyncMock(return_value=True)
    monkeypatch.setattr(service, 'verify_code', verify)
    assert await service.disable('account-a', code='proof') is True
    verify.assert_awaited_once_with('account-a', 'proof', allow_recovery=True)
    update, delete = [call.args[0] for call in session.execute.await_args_list]
    assert update.is_update and update.whereclause.compare(
        sqlalchemy.and_(TotpCredential.uuid == 'credential-a', TotpCredential.disabled_at.is_(None))
    )
    assert update.compile().params['disabled_at'] == NOW
    assert delete.is_delete and delete.whereclause.compare(TotpRecoveryCode.account_uuid == 'account-a')


@pytest.mark.parametrize('affected', [0, 1])
async def test_recovery_code_requires_matching_digest_and_unused_row(factor, monkeypatch, affected):
    service, _ = factor
    session = _session_for(service, monkeypatch)
    session.commit = AsyncMock()
    digest = hashlib.pbkdf2_hmac('sha256', b'ABCDEFGHJKLMNPQR', b'fixture-salt', 7).hex()
    session.scalars = AsyncMock(return_value=[SimpleNamespace(id=12, salt='fixture-salt', iterations=7, digest=digest)])
    session.execute.return_value = SimpleNamespace(rowcount=affected)
    assert await service.use_recovery_code('account-a', 'ABCD-EFGH-JKLM-NPQS') is False
    session.execute.assert_not_awaited()
    proof = 'abcd-efgh-jklm-npqr'
    with pytest.raises(totp.TotpInvalidCodeError):
        await service.verify_code('account-a', proof)
    if affected:
        assert await service.verify_code('account-a', proof, allow_recovery=True) is True
    else:
        with pytest.raises(totp.TotpInvalidCodeError):
            await service.verify_code('account-a', proof, allow_recovery=True)
    assert session.scalars.await_args.args[0].whereclause.compare(
        sqlalchemy.and_(TotpRecoveryCode.account_uuid == 'account-a', TotpRecoveryCode.used_at.is_(None))
    )
    update = session.execute.await_args.args[0]
    assert update.whereclause.compare(sqlalchemy.and_(TotpRecoveryCode.id == 12, TotpRecoveryCode.used_at.is_(None)))
    assert update.compile().params['used_at'] == NOW
    session.commit.assert_awaited_once()


def test_secret_leaves_and_literal_placeholders_keep_their_context():
    current = {
        'adapterSigningKeys': [{'value': 'abc123', 'flags': (False, 0, None, '')}],
        'publicKey': 'public',
        'tokenizer': 'literal',
    }
    masked = redact_secrets(current)
    assert masked == {
        'adapterSigningKeys': [{'value': '***', 'flags': ('***', '***', None, '')}],
        'publicKey': 'public',
        'tokenizer': 'literal',
    }
    submitted = {'adapterSigningKeys': [{'value': '***', 'flags': ('***', '***', '', None)}], 'publicKey': '***'}
    assert restore_secret_placeholders(submitted, current) == {
        'adapterSigningKeys': [{'value': 'abc123', 'flags': (False, 0, '', None)}],
        'publicKey': '***',
    }
    assert contains_secret_placeholder({'publicKey': '***', 'tokenizer': ['***']}) is False
    assert contains_secret_placeholder(submitted) is True
    with pytest.raises(ValueError, match='no existing value'):
        restore_secret_placeholders({'adapterSigningKeys': [{'missing': '***'}]}, current)


def test_url_redaction_preserves_blank_public_and_repeated_query_fields():
    current = {'callbackURL': 'https://demo@host.invalid/v1?A-Sig=one&A-Sig=two&sig=&region=west#section'}
    masked = {'callbackURL': 'https://***@host.invalid/v1?A-Sig=***&A-Sig=***&sig=&region=west#section'}
    assert redact_secrets(current) == masked
    assert restore_secret_placeholders(masked, current) == current
    assert redact_secrets({'callbackURL': 'https://[invalid'}) == {'callbackURL': '***'}
    with pytest.raises(ValueError, match='no existing value'):
        restore_secret_placeholders(masked, {'callbackURL': 'https://demo@host.invalid/v1?A-Sig=one'})


def _snapshot(limits):
    return EntitlementSnapshot(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        entitlement_revision=7,
        status='active',
        not_before=1,
        expires_at=100,
        limits=limits,
    )


@pytest.mark.parametrize(('members', 'expected'), [(None, -1), (0, -1), (1, 1)])
async def test_cloud_limit_projection_uses_requested_workspace_revision(members, expected):
    limits = {'bots.max': 0, 'pipelines.max': 2, 'plugins.max': 3, 'knowledge_bases.max': 4}
    if members is not None:
        limits['members.max'] = members
    resolve = AsyncMock(return_value=_snapshot(limits))
    resolver = SimpleNamespace(resolve=resolve)
    app = SimpleNamespace(deployment=SimpleNamespace(mode='cloud'), entitlement_resolver=resolver)
    assert await workspace_limits(app, 'workspace-a', minimum_revision=7) == {
        'max_bots': 0,
        'max_pipelines': 2,
        'max_extensions': 3,
        'max_knowledge_bases': 4,
        'max_members': expected,
    }
    resolve.assert_awaited_once_with('workspace-a', minimum_revision=7)


@pytest.mark.parametrize('missing', ['bots.max', 'pipelines.max', 'plugins.max', 'knowledge_bases.max'])
def test_cloud_resource_limits_must_be_explicit(missing):
    limits = {'bots.max': 1, 'pipelines.max': 1, 'plugins.max': 1, 'knowledge_bases.max': 1}
    del limits[missing]
    with pytest.raises(EntitlementUnavailableError, match=missing):
        entitlement_limitation(_snapshot(limits))


@pytest.mark.parametrize(
    ('limit', 'count', 'admitted'),
    [(2, 1, True), (2, 2, False), (2, 3, False), (0, 0, False), (-1, 3, True)],
)
async def test_self_hosted_knowledge_creation_limit(limit, count, admitted):
    context = ExecutionContext('instance-a', 'workspace-a', 1)
    rag = SimpleNamespace(
        get_all_knowledge_base_details=AsyncMock(return_value=[{} for _ in range(count)]),
        create_knowledge_base=AsyncMock(return_value=SimpleNamespace(uuid='created')),
    )
    config = SimpleNamespace(data={'system': {'limitation': {'max_knowledge_bases': limit}}})
    app = SimpleNamespace(instance_config=config, rag_mgr=rag)
    create = KnowledgeService(app).create_knowledge_base
    data = {'knowledge_engine_plugin_id': 'fixture/engine', 'defer_initialization': True}
    if admitted:
        assert await create(context, data) == 'created'
    else:
        with pytest.raises(ValueError, match='Maximum number'):
            await create(context, data)
        rag.create_knowledge_base.assert_not_awaited()
    if limit < 0:
        rag.get_all_knowledge_base_details.assert_not_awaited()
    else:
        rag.get_all_knowledge_base_details.assert_awaited_once_with(context)


@pytest.mark.parametrize('key', ['bots.max', 'members.max'])
def test_negative_cloud_limit_is_invalid_even_for_uncapped_seats(key):
    with pytest.raises(ValidationError, match='non-negative integer'):
        _snapshot({key: -1})


async def test_cloud_resolver_failure_preserves_admission_denial():
    denied = EntitlementUnavailableError('Workspace entitlement is not active', entitlement_revision=8)
    resolve = AsyncMock(side_effect=denied)
    app = SimpleNamespace(
        deployment=SimpleNamespace(mode='cloud'),
        entitlement_resolver=SimpleNamespace(resolve=resolve),
        instance_config=SimpleNamespace(data={'system': {'limitation': {'max_bots': -1}}}),
    )
    with pytest.raises(EntitlementUnavailableError) as error:
        await workspace_limits(app, 'workspace-a', minimum_revision=8)
    assert error.value.entitlement_revision == 8


async def test_bot_pipeline_and_combined_extension_caps_at_capacity(monkeypatch):
    context = ExecutionContext('instance-a', 'workspace-a', 2)
    limits = {'max_bots': 1, 'max_pipelines': 2, 'max_extensions': 3}
    counts = AsyncMock(side_effect=[Mock(scalar=lambda: 1), Mock(scalar=lambda: 2)])
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'system': {'limitation': limits}}),
        workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=context)),
        persistence_mgr=SimpleNamespace(execute_async=counts),
    )
    bots = BotService(app)
    monkeypatch.setattr(bots, 'get_bots', AsyncMock(return_value=[{}]))
    with pytest.raises(ValueError, match=r'Maximum number of bots \(1\) reached'):
        await bots.create_bot(context, {'name': 'test', 'adapter': 'test', 'adapter_config': {}})
    pipelines = PipelineService(app)
    monkeypatch.setattr(pipelines, 'get_pipelines', AsyncMock(return_value=[{}, {}]))
    with pytest.raises(ValueError, match=r'Maximum number of pipelines \(2\) reached'):
        await pipelines.create_pipeline(context, {'name': 'test'})
    with pytest.raises(ValueError, match=r'Maximum number of extensions \(3\) reached'):
        await MCPService(app).create_mcp_server(context, {'name': 'test', 'mode': 'http'})
    assert counts.await_count == 2


async def test_cloud_processor_quota_counts_pipelines_and_workflows_together():
    context = ExecutionContext('instance-a', 'workspace-a', 2)
    snapshot = SimpleNamespace(limit=lambda key: {'pipelines.max': 3}.get(key, -1), limits={})
    pipelines = SimpleNamespace(get_pipelines=AsyncMock(return_value=[{}, {}]))
    workflows = SimpleNamespace(get_workflows=AsyncMock(return_value=[{}]))
    app = SimpleNamespace(
        deployment=SimpleNamespace(mode='cloud'),
        entitlement_resolver=SimpleNamespace(resolve=AsyncMock(return_value=snapshot)),
        pipeline_service=pipelines,
        workflow_service=workflows,
    )
    # Two pipelines plus one workflow fill a three-processor plan for both kinds.
    for kind, service in (('pipeline', pipelines), ('workflow', workflows)):
        with pytest.raises(ValueError, match=r'Maximum number of processors \(3\) reached'):
            await ensure_processor_capacity(app, context, 'workspace-a', kind, service)
    workflows.get_workflows.return_value = []
    await ensure_processor_capacity(app, context, 'workspace-a', 'workflow', workflows)


async def test_self_hosted_workflow_limit_stays_separate(monkeypatch):
    context = ExecutionContext('instance-a', 'workspace-a', 2)
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'system': {'limitation': {'max_pipelines': 1, 'max_workflows': 2}}}),
    )
    workflows = WorkflowService(app)
    monkeypatch.setattr(workflows, 'get_workflows', AsyncMock(return_value=[{}]))
    await ensure_processor_capacity(app, context, 'workspace-a', 'workflow', workflows)
    monkeypatch.setattr(workflows, 'get_workflows', AsyncMock(return_value=[{}, {}]))
    with pytest.raises(ValueError, match=r'Maximum number of workflows \(2\) reached'):
        await workflows.create_workflow(context, {'name': 'test'})


def _key_context():
    return RequestContext(
        instance_uuid='instance-a',
        placement_generation=3,
        request_id='request',
        auth_type='user-token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='issuer'),
        workspace=WorkspaceContext('workspace-a', 'membership', 'owner', frozenset({Permission.RESOURCE_VIEW.value})),
    )


async def test_api_key_creation_records_issuer_digest_and_explicit_empty_scope(monkeypatch):
    execute = AsyncMock(side_effect=[None, Mock(first=Mock(return_value=SimpleNamespace(id=1)))])
    persistence = SimpleNamespace(execute_async=execute, serialize_model=lambda *_: {'id': 1, 'key_hash': 'hidden'})
    service = apikey.ApiKeyService(SimpleNamespace(persistence_mgr=persistence))
    token = Mock(return_value='synthetic')
    monkeypatch.setattr(apikey, 'secrets', SimpleNamespace(token_urlsafe=token))
    monkeypatch.setattr(service, '_utcnow', lambda: NOW)
    local_time = datetime.timezone(datetime.timedelta(hours=3))
    expiry = datetime.datetime(2026, 1, 1, 3, 0, 0, 1, tzinfo=local_time)
    with pytest.raises(ValueError, match='future'):
        await service.create_api_key(_key_context(), 'Fixture', expires_at=expiry.replace(microsecond=0))
    execute.assert_not_awaited()
    created = await service.create_api_key(_key_context(), 'Fixture', scopes=[], expires_at=expiry)
    assert created == {'id': 1, 'key': 'lbk_synthetic', 'secret_available': True}
    token.assert_called_once_with(32)
    params = execute.await_args_list[0].args[0].compile().params
    assert params['key_hash'] == hashlib.sha256(b'lbk_synthetic').hexdigest()
    assert (params['workspace_uuid'], params['created_by_account_uuid']) == ('workspace-a', 'issuer')
    assert params['scopes'] == []
    assert params['expires_at'] == NOW + datetime.timedelta(microseconds=1)


@pytest.mark.parametrize(
    ('state', 'expiry_us', 'accepted'),
    [
        ('missing', None, False),
        ('revoked', None, False),
        ('active', -1, False),
        ('active', 0, False),
        ('active', 1, True),
    ],
)
async def test_api_key_tenant_reread_controls_identity_and_expiry(monkeypatch, state, expiry_us, accepted):
    secret = 'lbk_fixture'
    digest = hashlib.sha256(secret.encode()).hexdigest()
    discovery = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(id=9, workspace_uuid='workspace-a')))
    scoped_key = SimpleNamespace(
        id=9,
        uuid='scoped-key',
        scopes=[Permission.RESOURCE_VIEW.value],
        status=state,
        expires_at=None if expiry_us is None else NOW + datetime.timedelta(microseconds=expiry_us),
    )
    scoped = SimpleNamespace(scalar=AsyncMock(return_value=None if state == 'missing' else scoped_key))
    active_session = None

    @asynccontextmanager
    async def tenant_uow(workspace):
        nonlocal active_session
        assert workspace == 'workspace-a'
        active_session = scoped
        try:
            yield
        finally:
            active_session = None

    persistence = SimpleNamespace(
        api_key_discovery_uow=Mock(return_value=nullcontext(SimpleNamespace(session=discovery))),
        tenant_uow=tenant_uow,
        current_session=lambda: active_session,
        execute_async=AsyncMock(return_value=Mock(scalar_one_or_none=Mock(return_value=9))),
    )
    binding = SimpleNamespace(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=3)
    bind = AsyncMock(return_value=binding)
    service = apikey.ApiKeyService(
        SimpleNamespace(
            instance_config=SimpleNamespace(data={}),
            persistence_mgr=persistence,
            workspace_service=SimpleNamespace(get_execution_binding=bind),
        )
    )
    monkeypatch.setattr(service, '_utcnow', lambda: NOW)
    identity = await service.authenticate_api_key(secret)
    persistence.api_key_discovery_uow.assert_called_once_with(digest)
    assert discovery.scalar.await_args.args[0].whereclause.compare(ApiKey.key_hash == digest)
    assert scoped.scalar.await_args.args[0].whereclause.compare(
        sqlalchemy.and_(ApiKey.id == 9, ApiKey.workspace_uuid == 'workspace-a', ApiKey.key_hash == digest)
    )
    if accepted:
        assert identity == apikey.ApiKeyIdentity(
            'instance-a', 'workspace-a', 3, 'scoped-key', frozenset({Permission.RESOURCE_VIEW.value})
        )
        bind.assert_awaited_once_with('workspace-a')
        assert persistence.execute_async.await_args.args[0].compile().params['last_used_at'] == NOW
    else:
        assert identity is None
        bind.assert_not_awaited()
        persistence.execute_async.assert_not_awaited()


@pytest.mark.parametrize(('presented', 'queries'), [('LBK_fixture', 0), ('lbk_unregistered', 1)])
async def test_mismatched_global_secret_only_discovers_prefixed_keys(presented, queries):
    lookup = AsyncMock(return_value=Mock(first=lambda: None))
    bind = AsyncMock()
    service = apikey.ApiKeyService(
        SimpleNamespace(
            instance_config=SimpleNamespace(data={'api': {'global_api_key': 'local-fixture'}}),
            persistence_mgr=SimpleNamespace(execute_async=lookup),
            workspace_service=SimpleNamespace(get_execution_binding=bind),
        )
    )
    assert await service.authenticate_api_key(presented) is None
    assert lookup.await_count == queries
    if queries:
        digest = hashlib.sha256(presented.encode()).hexdigest()
        assert lookup.await_args.args[0].whereclause.compare(ApiKey.key_hash == digest)
    bind.assert_not_awaited()
