from __future__ import annotations

import datetime
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy
import jwt
from quart import Quart
from langbot_plugin.box.models import BoxSpec
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.controller.groups.workspaces import (
    InvitationsRouterGroup,
    WorkspacesRouterGroup,
)
from langbot.pkg.api.http.controller.groups.system import SystemRouterGroup
from langbot.pkg.api.http.controller.groups.apikeys import ApiKeysRouterGroup
from langbot.pkg.api.http.controller.groups.user import UserRouterGroup
from langbot.pkg.api.http.service.apikey import ApiKeyService
from langbot.pkg.api.http.service.user import ControlPlaneDirectoryRequiredError, UserService
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence import apikey
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import (
    Workspace,
    WorkspaceExecutionState,
    WorkspaceInvitation,
    WorkspaceMembership,
)
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.workspace.collaboration import WorkspaceCollaborationService
from langbot.pkg.workspace.service import WorkspaceService
from langbot.pkg.workspace.policy import CloudWorkspacePolicy


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _network_stub_client(**attrs):
    defaults = {
        'upload_file': AsyncMock(),
        'download_file': AsyncMock(return_value=b''),
        'prepare_artifact': AsyncMock(return_value={}),
        'cleanup_run_files': AsyncMock(),
    }
    defaults.update(attrs)
    return SimpleNamespace(**defaults)


@pytest.fixture
async def new_workspace_api(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "workspace-api.db"}')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    application = SimpleNamespace()
    application.persistence_mgr = PersistenceManager(application)
    application.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    application.instance_config = SimpleNamespace(
        data={
            'system': {
                'jwt': {'secret': 'workspace-api-secret', 'expire': 3600},
                'allow_modify_login_info': True,
            },
            'api': {'global_api_key': '', 'webui_url': 'https://langbot.example'},
        }
    )
    from langbot.pkg.api.application import ApplicationAPI

    application.application_api = ApplicationAPI(application)
    application.logger = logging.getLogger('workspace-api-test')
    application.workspace_service = WorkspaceService(
        application,
        instance_uuid='instance-workspace-api',
    )
    await application.workspace_service.ensure_singleton_workspace()
    application.workspace_collaboration_service = WorkspaceCollaborationService(
        application,
        application.workspace_service,
    )
    application.user_service = UserService(application)
    application.apikey_service = ApiKeyService(application)

    quart_app = Quart(__name__)
    await WorkspacesRouterGroup(application, quart_app).initialize()
    await InvitationsRouterGroup(application, quart_app).initialize()
    await ApiKeysRouterGroup(application, quart_app).initialize()
    await UserRouterGroup(application, quart_app).initialize()
    await SystemRouterGroup(application, quart_app).initialize()

    yield application, quart_app.test_client(), engine
    await engine.dispose()


@pytest.fixture
async def workspace_api(new_workspace_api):
    application, client, engine = new_workspace_api
    init_response = await client.post(
        '/api/v1/user/init',
        json={'user': 'owner@example.com', 'password': 'owner-password'},
    )
    assert init_response.status_code == 200
    auth_response = await client.post(
        '/api/v1/user/auth',
        json={'user': 'owner@example.com', 'password': 'owner-password'},
    )
    assert auth_response.status_code == 200
    owner_token = (await auth_response.get_json())['data']['token']

    return application, client, engine, owner_token


def _auth(token: str, workspace_uuid: str | None = None) -> dict[str, str]:
    headers = {'Authorization': f'Bearer {token}'}
    if workspace_uuid is not None:
        headers['X-Workspace-Id'] = workspace_uuid
    return headers


async def test_daily_message_quota(workspace_api, monkeypatch):
    import asyncio
    from langbot.pkg.cloud import message_quota

    ap, client, _, token = workspace_api
    current = '/api/v1/workspaces/current'
    start = datetime.datetime(2026, 11, 20, tzinfo=datetime.UTC)
    monkeypatch.setattr(message_quota, 'period_start', lambda: start)

    async def get(path):
        response = await client.get(path, headers=_auth(token))
        assert response.status_code == 200
        return (await response.get_json())['data']

    workspace = await get(current)
    ws = workspace['workspace']['uuid']
    unlimited = await get(current + '/message-quota')
    assert (
        unlimited
        == workspace['message_quota']
        == {
            'enforced': False,
            'limit': -1,
            'used': 0,
            'remaining': -1,
            'period': 'day',
            'timezone': 'UTC',
            'period_start': '2026-11-20T00:00:00Z',
            'resets_at': '2026-11-21T00:00:00Z',
        }
    )
    assert await message_quota.daily_message_quota(ap, ws, reserve=True) == (True, unlimited)
    ap.deployment = SimpleNamespace(mode='cloud')
    snapshot = SimpleNamespace(limits={})
    ap.entitlement_resolver = SimpleNamespace(resolve=AsyncMock(return_value=snapshot))
    for limits in ({}, {'messages.daily': 0}):
        snapshot.limits = limits
        assert await message_quota.daily_message_quota(ap, ws, reserve=True) == (True, unlimited)
    snapshot.limits = {'messages.daily': 2}
    limited = await get(current + '/message-quota')
    assert limited == dict(unlimited, enforced=True, limit=2, remaining=2)
    results = await asyncio.gather(*(message_quota.daily_message_quota(ap, ws, reserve=True) for _ in range(10)))
    assert sum(accepted for accepted, _ in results) == 2
    exhausted = await get(current + '/message-quota')
    assert exhausted == (await get(current))['message_quota'] == dict(limited, used=2, remaining=0)
    start += datetime.timedelta(days=1)
    accepted, fresh = await message_quota.daily_message_quota(ap, ws, reserve=True)
    assert accepted and fresh['used'] == 1 and fresh['period_start'] == exhausted['resets_at']


async def test_daily_message_quota_warning_email(workspace_api, monkeypatch):
    import asyncio
    from langbot.pkg.cloud import message_quota, quota_warning
    from langbot.pkg.entity.persistence.workspace import WorkspaceMessageUsageDaily as Usage
    from langbot.pkg.notification.email import EmailSendResult, EmailService

    ap, client, engine, token = workspace_api
    start = datetime.datetime(2026, 11, 20, tzinfo=datetime.UTC)
    monkeypatch.setattr(message_quota, 'period_start', lambda: start)
    monkeypatch.setattr(quota_warning, '_settled', set())
    sent: list[dict] = []
    outcome = {'status': 'sent'}

    async def fake_send(self, *, to, subject, text, html, purpose='email'):
        sent.append({'to': to, 'subject': subject, 'text': text, 'html': html})
        return EmailSendResult(status=outcome['status'], provider='resend')

    monkeypatch.setattr(EmailService, 'capability', lambda self: {'enabled': True, 'provider': 'resend'})
    monkeypatch.setattr(EmailService, 'send', fake_send)

    response = await client.get('/api/v1/workspaces/current', headers=_auth(token))
    ws = (await response.get_json())['data']['workspace']['uuid']
    ap.deployment = SimpleNamespace(mode='cloud')
    snapshot = SimpleNamespace(limits={'messages.daily': 10})
    ap.entitlement_resolver = SimpleNamespace(resolve=AsyncMock(return_value=snapshot))

    async def reserve(count):
        for _ in range(count):
            await message_quota.daily_message_quota(ap, ws, reserve=True)
        await asyncio.gather(*list(quota_warning._tasks))

    async def warned_at(day):
        async with engine.connect() as connection:
            return (
                await connection.execute(
                    sqlalchemy.select(Usage.quota_warning_at).where(Usage.workspace_uuid == ws, Usage.usage_date == day)
                )
            ).scalar_one()

    await reserve(7)
    assert sent == [] and await warned_at(start.date()) is None

    # A failed delivery releases the claim so the next message retries.
    outcome['status'] = 'failed'
    await reserve(1)
    assert len(sent) == 1 and await warned_at(start.date()) is None

    outcome['status'] = 'sent'
    await asyncio.gather(*(message_quota.daily_message_quota(ap, ws, reserve=True) for _ in range(4)))
    await asyncio.gather(*list(quota_warning._tasks))
    assert len(sent) == 2 and await warned_at(start.date()) is not None
    mail = sent[-1]
    assert mail['to'] == ['owner@example.com']
    # The owner's account language wins; without Space the Workspace language is used.
    async with ap.persistence_mgr.tenant_uow(ws) as uow:
        owner = (await uow.execute(sqlalchemy.select(User.uuid))).scalars().first()
    ap.deployment.instance_uuid = 'instance'
    fetch = AsyncMock(return_value={owner: 'zh_Hans'})
    ap.cloud_owner_languages = SimpleNamespace(fetch_owner_languages=fetch)
    warn = {'used': 8, 'limit': 10, 'usage_date': start.date()}
    assert await quota_warning.send_warning(ap, ws, **warn) == 'sent'
    assert '今日消息已用' in sent.pop()['subject']
    fetch.side_effect = RuntimeError('space down')
    assert await quota_warning.send_warning(ap, ws, **warn) == 'sent'
    assert "of today's messages" in sent.pop()['subject']
    assert "of today's messages (" in mail['subject'] and '/10)' in mail['subject']
    assert 'https://langbot.example/home/monitoring?workspace=' + ws + '&amp;open=plans' in mail['html']
    assert '2026-11-21 00:00 UTC' in mail['text']

    # Once settled, more messages the same day never mail again, even from a new process.
    quota_warning._settled.clear()
    quota_warning.maybe_schedule(ap, ws, used=10, limit=10, usage_date=start.date())
    await reserve(3)
    assert len(sent) == 2

    # The next UTC day warns again; unlimited plans never warn.
    start += datetime.timedelta(days=1)
    await reserve(8)
    assert len(sent) == 3
    start += datetime.timedelta(days=1)
    snapshot.limits = {}
    await reserve(20)
    assert len(sent) == 3


def test_daily_quota_warning_email_render():
    from langbot.pkg.cloud.quota_warning import render_quota_warning_email, warning_threshold

    assert [warning_threshold(limit) for limit in (1, 2, 10, 50, 51)] == [1, 2, 8, 40, 41]
    subject, text, body = render_quota_warning_email(
        workspace_name='客服 <bot>',
        used=40,
        limit=50,
        resets_at=datetime.datetime(2026, 11, 22),
        message_language='zh_Hans',
        plans_url='https://cloud.langbot.app/home/monitoring?workspace=w&open=plans',
    )
    assert subject == '[LangBot] 「客服 <bot>」今日消息已用 80%（40/50）'
    assert '客服 &lt;bot&gt;' in body and '<bot>' not in body
    assert '2026-11-22 00:00 UTC（北京时间 08:00）' in text and '剩余: 10 条' in text
    assert 'width:80%' in body and '查看套餐' in body
    _, text, body = render_quota_warning_email(
        workspace_name='Support',
        used=55,
        limit=50,
        resets_at=datetime.datetime(2026, 11, 22),
        message_language='en_US',
        plans_url=None,
    )
    assert 'Remaining: 0 messages' in text and 'width:100%' in body and 'View plans' not in body


@pytest.mark.skipif('backend' not in BoxSpec.model_fields, reason='requires in-tree Box SDK')
async def test_workspace_sandbox_reset_clears_only_its_overrides_and_is_idempotent(workspace_api):
    from langbot.pkg.box.service import BoxService
    from langbot.pkg.box.settings import get_settings, set_backend

    ap, client, engine, token = workspace_api
    current = (await (await client.get('/api/v1/workspaces/current', headers=_auth(token))).get_json())['data']
    ws = current['workspace']['uuid']
    created = await client.post(
        '/api/v1/apikeys',
        headers=_auth(token, ws),
        json={'name': 'Reset test', 'scopes': ['workspace.view', 'workspace.update']},
    )
    key = (await created.get_json())['data']['key']['key']
    headers = {'X-API-Key': key, 'X-Workspace-Id': 'reset-other'}
    async with engine.begin() as connection:
        await connection.execute(
            sqlalchemy.insert(Workspace).values(
                uuid='reset-other', instance_uuid='reset-other-instance', name='Other', slug='reset-other'
            )
        )
        await connection.execute(
            sqlalchemy.insert(WorkspaceMetadata).values(workspace_uuid=ws, key='unrelated', value='keep')
        )
    await set_backend(
        ap,
        ws,
        'e2b',
        e2b_config={'api_key': 'workspace-private-key'},
        e2b_source='platform',
        limits={'timeout_sec': 60},
    )
    assert (await get_settings(ap, ws))['e2b_source'] == 'platform'
    await set_backend(ap, 'reset-other', 'nsjail', e2b_config={'api_key': 'other-private-key'}, limits={'cpus': 1})
    other = await get_settings(ap, 'reset-other')
    ap.instance_config.data['box'] = {'e2b': {'api_key': 'deployment-private-key'}}
    box = BoxService(
        ap,
        client=_network_stub_client(
            get_backends=AsyncMock(return_value=[{'name': 'docker', 'available': True}]),
            get_backend_info=AsyncMock(return_value={'name': 'docker'}),
        ),
    )
    box._available = True
    ap.box_service = box
    for _ in range(2):
        reset = await client.delete('/api/v1/workspaces/current/sandbox', headers=headers)
        assert reset.status_code == 200
        assert (await reset.get_json())['data'] == {'reset': True}
        visible = await client.get('/api/v1/workspaces/current/sandbox', headers=headers)
        public = (await visible.get_json())['data']
        assert public['backend'] is None and public['effective_backend'] == 'docker'
        assert public['limits'] == {} and public['e2b']['source'] == 'deployment'
        assert public['e2b']['api_key_configured']
        assert 'private-key' not in await reset.get_data(as_text=True)
        assert await get_settings(ap, ws) == {'backend': None, 'e2b': None, 'e2b_source': None, 'limits': None}
        assert await get_settings(ap, 'reset-other') == other
    async with engine.begin() as connection:
        kept = await connection.execute(
            sqlalchemy.select(WorkspaceMetadata.value).where(
                WorkspaceMetadata.workspace_uuid == ws, WorkspaceMetadata.key == 'unrelated'
            )
        )
        assert kept.scalar_one() == 'keep'

    await set_backend(ap, ws, 'docker', limits={'timeout_sec': 30})
    box.client.get_backends.reset_mock()
    box.client.get_backends.side_effect = RuntimeError('Runtime unavailable')
    reset = await client.delete('/api/v1/workspaces/current/sandbox', headers=headers)
    assert reset.status_code == 200 and (await reset.get_json())['data'] == {'reset': True}
    assert await get_settings(ap, ws) == {'backend': None, 'e2b': None, 'e2b_source': None, 'limits': None}
    box.client.get_backends.assert_not_awaited()


@pytest.mark.parametrize('failure_stage', ['execute', 'commit'])
async def test_workspace_sandbox_reset_rolls_back_and_masks_storage_errors(workspace_api, monkeypatch, failure_stage):
    from sqlalchemy.ext.asyncio import AsyncSessionTransaction

    from langbot.pkg.box.service import BoxService
    from langbot.pkg.box.settings import get_settings, set_backend
    from langbot.pkg.persistence.tenant_uow import TenantUnitOfWork

    ap, client, _, token = workspace_api
    current = (await (await client.get('/api/v1/workspaces/current', headers=_auth(token))).get_json())['data']
    workspace_uuid = current['workspace']['uuid']
    headers = _auth(token, workspace_uuid)
    ap.box_service = BoxService(ap, client=_network_stub_client())
    await set_backend(
        ap, workspace_uuid, 'docker', e2b_config={'api_key': 'saved-private-key'}, limits={'timeout_sec': 60}
    )
    before = await get_settings(ap, workspace_uuid)
    original_execute = TenantUnitOfWork.execute
    original_commit = AsyncSessionTransaction.commit
    deleted = False
    private_error = 'storage-private-error-must-not-escape'

    async def execute(uow, statement, *args, **kwargs):
        nonlocal deleted
        result = await original_execute(uow, statement, *args, **kwargs)
        if isinstance(statement, sqlalchemy.sql.dml.Delete) and statement.table.name == WorkspaceMetadata.__tablename__:
            deleted = True
            if failure_stage == 'execute':
                raise RuntimeError(private_error)
        return result

    async def commit(transaction):
        if deleted:
            raise RuntimeError(private_error)
        return await original_commit(transaction)

    with monkeypatch.context() as patch:
        patch.setattr(TenantUnitOfWork, 'execute', execute)
        if failure_stage == 'commit':
            patch.setattr(AsyncSessionTransaction, 'commit', commit)
        failed = await client.delete('/api/v1/workspaces/current/sandbox', headers=headers)

    assert deleted
    assert failed.status_code == 400
    public = await failed.get_data(as_text=True)
    assert 'Sandbox settings could not be reset' in public
    assert private_error not in public and 'saved-private-key' not in public
    assert await get_settings(ap, workspace_uuid) == before
    retried = await client.delete('/api/v1/workspaces/current/sandbox', headers=headers)
    assert retried.status_code == 200 and (await retried.get_json())['data'] == {'reset': True}
    assert await get_settings(ap, workspace_uuid) == {'backend': None, 'e2b': None, 'e2b_source': None, 'limits': None}


async def test_account_bootstrap_uses_the_account_resolved_from_the_token(workspace_api):
    application, client, _, owner_token = workspace_api
    account = await application.user_service.get_authenticated_account(owner_token)

    application.user_service.get_authenticated_account = AsyncMock(return_value=account)
    application.user_service.get_user_by_email = AsyncMock(return_value=None)

    response = await client.get('/api/v1/workspaces/bootstrap', headers=_auth(owner_token))

    assert response.status_code == 200
    application.user_service.get_user_by_email.assert_not_awaited()


async def test_fresh_sqlite_login_returns_current_workspace_and_user_info(workspace_api):
    _, client, _, owner_token = workspace_api

    current_response = await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))
    assert current_response.status_code == 200
    current = (await current_response.get_json())['data']
    assert current['workspace']['uuid']
    assert current['membership']['email'] == 'owner@example.com'
    assert current['membership']['role'] == 'owner'

    info_response = await client.get('/api/v1/user/info', headers=_auth(owner_token))
    assert info_response.status_code == 200
    info = (await info_response.get_json())['data']
    assert info['account_uuid'] == current['membership']['account_uuid']
    assert info['user'] == 'owner@example.com'


async def test_user_info_uses_the_account_resolved_from_the_token(workspace_api):
    application, client, _, owner_token = workspace_api
    account = await application.user_service.get_authenticated_account(owner_token)

    application.user_service.get_authenticated_account = AsyncMock(return_value=account)
    application.user_service.get_user_by_email = AsyncMock(return_value=None)

    response = await client.get('/api/v1/user/info', headers=_auth(owner_token))

    assert response.status_code == 200
    info = (await response.get_json())['data']
    assert info['account_uuid'] == account.uuid
    assert info['user'] == account.user
    application.user_service.get_user_by_email.assert_not_awaited()


async def test_authenticated_system_info_reads_workspace_wizard_metadata(workspace_api):
    application, client, _, owner_token = workspace_api

    current_response = await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))
    workspace_uuid = (await current_response.get_json())['data']['workspace']['uuid']
    progress = {'step': 3, 'selected_adapter': 'telegram'}
    await application.persistence_mgr.execute_async(
        sqlalchemy.insert(WorkspaceMetadata),
        [
            {
                'workspace_uuid': workspace_uuid,
                'key': 'wizard_status',
                'value': 'completed',
            },
            {
                'workspace_uuid': workspace_uuid,
                'key': 'wizard_progress',
                'value': json.dumps(progress),
            },
        ],
    )

    response = await client.get(
        '/api/v1/system/info',
        headers=_auth(owner_token, workspace_uuid),
    )

    assert response.status_code == 200
    data = (await response.get_json())['data']
    assert data['wizard_status'] == 'completed'
    assert data['wizard_progress'] == progress


async def test_owner_invites_second_account_and_secret_is_not_persisted(workspace_api):
    application, client, engine, owner_token = workspace_api

    current_response = await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))
    assert current_response.status_code == 200
    current = (await current_response.get_json())['data']
    workspace_uuid = current['workspace']['uuid']
    assert current['membership']['role'] == 'owner'
    assert 'member.invite' in current['permissions']
    assert 'owner.transfer' not in current['permissions']

    invite_response = await client.post(
        f'/api/v1/workspaces/{workspace_uuid}/invitations',
        headers=_auth(owner_token, workspace_uuid),
        json={'email': 'member@example.com', 'role': 'viewer'},
    )
    assert invite_response.status_code == 200
    invite_data = (await invite_response.get_json())['data']
    invitation_token = invite_data['token']
    assert invitation_token.startswith('lbi_')
    assert invite_data['link'] == f'https://langbot.example/invitations/accept#token={invitation_token}'
    assert invite_data['delivery'] == {'status': 'link_only', 'provider': None}
    assert 'token_hash' not in invite_data['invitation']

    async with engine.connect() as connection:
        persisted_token_hash = await connection.scalar(
            sqlalchemy.select(WorkspaceInvitation.token_hash).where(
                WorkspaceInvitation.uuid == invite_data['invitation']['uuid']
            )
        )
        assert persisted_token_hash is not None
        assert persisted_token_hash != invitation_token

    inspect_response = await client.post(
        '/api/v1/invitations/inspect',
        json={'token': invitation_token},
    )
    assert inspect_response.status_code == 200
    inspected = (await inspect_response.get_json())['data']
    assert set(inspected['workspace']) == {'name', 'slug'}
    assert inspected['workspace'] == {key: current['workspace'][key] for key in ('name', 'slug')}
    assert set(inspected['invitation']) == {'masked_email', 'role', 'status', 'expires_at'}
    assert inspected['invitation']['masked_email'] == 'm***@example.com'
    assert 'member@example.com' not in str(inspected)
    assert inspected['invitation']['role'] == 'viewer'
    assert inspected['invitation']['status'] == 'pending'
    assert inspected['invitation']['expires_at']

    accept_response = await client.post(
        '/api/v1/invitations/accept',
        json={
            'token': invitation_token,
            'registration': {
                'email': 'member@example.com',
                'password': 'member-password',
            },
        },
    )
    assert accept_response.status_code == 200
    member_registration = (await accept_response.get_json())['data']
    assert member_registration == {'workspace_uuid': workspace_uuid, 'login_required': True}

    member_login_response = await client.post(
        '/api/v1/user/auth',
        json={'user': 'member@example.com', 'password': 'member-password'},
    )
    assert member_login_response.status_code == 200
    member_token = (await member_login_response.get_json())['data']['token']

    reused_response = await client.post(
        '/api/v1/invitations/accept',
        json={
            'token': invitation_token,
            'registration': {
                'email': 'member@example.com',
                'password': 'member-password',
            },
        },
    )
    assert reused_response.status_code == 400
    assert (await reused_response.get_json())['code'] == 'invitation_used'

    member_current_response = await client.get(
        '/api/v1/workspaces/current',
        headers=_auth(member_token, workspace_uuid),
    )
    assert member_current_response.status_code == 200
    member_current = (await member_current_response.get_json())['data']
    assert member_current['membership']['role'] == 'viewer'
    assert 'member.invite' not in member_current['permissions']

    transfer_response = await client.patch(
        f'/api/v1/workspaces/{workspace_uuid}/members/{member_current["membership"]["account_uuid"]}',
        headers=_auth(owner_token, workspace_uuid),
        json={'role': 'owner'},
    )
    assert transfer_response.status_code == 403
    assert (await transfer_response.get_json())['code'] == 'permission_denied'

    forbidden_invite = await client.post(
        f'/api/v1/workspaces/{workspace_uuid}/invitations',
        headers=_auth(member_token, workspace_uuid),
        json={'email': 'third@example.com', 'role': 'viewer'},
    )
    assert forbidden_invite.status_code == 403
    assert (await forbidden_invite.get_json())['code'] == 'permission_denied'


async def test_workspace_member_list_returns_display_name_and_email(workspace_api):
    _, client, engine, owner_token = workspace_api

    current_response = await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))
    current = (await current_response.get_json())['data']
    workspace_uuid = current['workspace']['uuid']
    owner_uuid = current['membership']['account_uuid']

    async with engine.begin() as connection:
        await connection.execute(
            sqlalchemy.update(User).where(User.uuid == owner_uuid).values(user='Owner Display Name')
        )

    response = await client.get(
        f'/api/v1/workspaces/{workspace_uuid}/members',
        headers=_auth(owner_token, workspace_uuid),
    )

    assert response.status_code == 200
    members = (await response.get_json())['data']['members']
    assert len(members) == 1
    assert members[0]['display_name'] == 'Owner Display Name'
    assert members[0]['email'] == 'owner@example.com'


async def test_oss_invitation_accept_requires_logout_before_registration(workspace_api):
    _, client, _, owner_token = workspace_api

    response = await client.post(
        '/api/v1/invitations/accept',
        headers={'Authorization': f'Bearer {owner_token}'},
        json={'token': 'lbi_pending-invitation'},
    )

    assert response.status_code == 409
    assert (await response.get_json())['code'] == 'invitation_logout_required'


async def test_invalid_bearer_on_cloud_invitation_is_authentication_failure(workspace_api):
    application, client, _, _ = workspace_api
    application.deployment = SimpleNamespace(mode='cloud')

    response = await client.post(
        '/api/v1/invitations/accept',
        headers={'Authorization': 'Bearer definitely-not-a-jwt'},
        json={'token': 'lbi_not-a-real-invitation'},
    )

    assert response.status_code == 401
    assert await response.get_json() == {
        'code': 'invalid_authentication',
        'msg': 'Invalid authentication credentials',
    }


async def test_workspace_selector_and_path_cannot_escape_membership(workspace_api):
    _, client, _, owner_token = workspace_api

    unknown_uuid = '00000000-0000-0000-0000-000000000099'
    selector_response = await client.get(
        '/api/v1/workspaces/current',
        headers=_auth(owner_token, unknown_uuid),
    )
    assert selector_response.status_code == 404
    assert (await selector_response.get_json())['code'] == 'resource_not_found'

    path_response = await client.get(
        f'/api/v1/workspaces/{unknown_uuid}',
        headers=_auth(owner_token),
    )
    assert path_response.status_code == 404
    assert (await path_response.get_json())['code'] == 'resource_not_found'


async def test_oss_rejects_second_workspace(workspace_api):
    _, client, _, owner_token = workspace_api

    response = await client.post('/api/v1/workspaces', headers=_auth(owner_token), json={'name': 'Second'})
    assert response.status_code == 403
    assert (await response.get_json())['code'] == 'edition_limit'


async def test_jwt_uses_account_uuid_and_disabled_account_is_rejected(workspace_api):
    _, client, engine, owner_token = workspace_api
    payload = jwt.decode(
        owner_token,
        'workspace-api-secret',
        algorithms=['HS256'],
        audience='langbot-instance:instance-workspace-api',
        issuer='langbot-core',
    )
    assert payload['sub']
    assert payload['sub'] != payload['user']

    async with engine.begin() as connection:
        await connection.execute(sqlalchemy.update(User).where(User.uuid == payload['sub']).values(status='disabled'))

    response = await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))
    assert response.status_code == 401
    assert (await response.get_json())['code'] == 'invalid_authentication'


async def test_api_key_secret_is_one_time_and_viewer_cannot_manage_keys(workspace_api):
    application, client, _engine, owner_token = workspace_api
    current_response = await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))
    workspace_uuid = (await current_response.get_json())['data']['workspace']['uuid']

    create_response = await client.post(
        '/api/v1/apikeys',
        headers=_auth(owner_token, workspace_uuid),
        json={'name': 'E2E automation', 'scopes': ['resource.view']},
    )
    assert create_response.status_code == 200
    created = (await create_response.get_json())['data']['key']
    assert created['key'].startswith('lbk_')
    assert created['secret_available'] is True
    assert 'key_hash' not in created

    list_response = await client.get('/api/v1/apikeys', headers=_auth(owner_token, workspace_uuid))
    listed = (await list_response.get_json())['data']['keys']
    assert len(listed) == 1
    assert 'key' not in listed[0]
    assert 'key_hash' not in listed[0]
    assert listed[0]['secret_available'] is False
    identity = await application.apikey_service.authenticate_api_key(created['key'])
    assert identity is not None
    assert identity.workspace_uuid == workspace_uuid
    assert identity.permissions == frozenset({'resource.view'})

    invite_response = await client.post(
        f'/api/v1/workspaces/{workspace_uuid}/invitations',
        headers=_auth(owner_token, workspace_uuid),
        json={'email': 'viewer@example.com', 'role': 'viewer'},
    )
    invitation_token = (await invite_response.get_json())['data']['token']
    accept_response = await client.post(
        '/api/v1/invitations/accept',
        json={
            'token': invitation_token,
            'registration': {'email': 'viewer@example.com', 'password': 'viewer-password'},
        },
    )
    assert accept_response.status_code == 200
    assert (await accept_response.get_json())['data']['login_required'] is True
    login_response = await client.post(
        '/api/v1/user/auth',
        json={'user': 'viewer@example.com', 'password': 'viewer-password'},
    )
    assert login_response.status_code == 200
    viewer_token = (await login_response.get_json())['data']['token']
    forbidden = await client.post(
        '/api/v1/apikeys',
        headers=_auth(viewer_token, workspace_uuid),
        json={'name': 'forbidden'},
    )
    assert forbidden.status_code == 403
    assert (await forbidden.get_json())['code'] == 'permission_denied'


async def test_api_key_context_returns_bound_identity_without_workspace_permission(workspace_api):
    application, client, _, owner_token = workspace_api
    current_response = await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))
    workspace_uuid = (await current_response.get_json())['data']['workspace']['uuid']

    create_response = await client.post(
        '/api/v1/apikeys',
        headers=_auth(owner_token, workspace_uuid),
        json={'name': 'Context probe', 'scopes': []},
    )
    assert create_response.status_code == 200
    created = (await create_response.get_json())['data']['key']

    missing_auth = await client.get('/api/v1/system/context')
    assert missing_auth.status_code == 401

    invalid_auth = await client.get(
        '/api/v1/system/context',
        headers={'X-API-Key': 'lbk_invalid'},
    )
    assert invalid_auth.status_code == 401

    invalid_capabilities = await client.get(
        '/api/v1/system/capabilities',
        headers={'X-API-Key': 'lbk_invalid'},
    )
    assert invalid_capabilities.status_code == 401

    response = await client.get(
        '/api/v1/system/context',
        headers={
            'X-API-Key': created['key'],
            'X-Workspace-Id': 'caller-selected-workspace-must-be-ignored',
        },
    )

    assert response.status_code == 200
    assert (await response.get_json())['data'] == {
        'instance_uuid': application.workspace_service.instance_uuid,
        'workspace_uuid': workspace_uuid,
        'api_key_id': created['uuid'],
        'permissions': [],
    }

    capabilities_response = await client.get(
        '/api/v1/system/capabilities',
        headers={
            'X-API-Key': created['key'],
            'X-Workspace-Id': 'caller-selected-workspace-must-be-ignored',
        },
    )
    assert capabilities_response.status_code == 200
    capabilities = (await capabilities_response.get_json())['data']
    assert capabilities['schema_version'] == 1
    assert sorted(capabilities['operations']) == sorted(
        [
            'operation.invoke',
            'operation.stream',
            'operation.binary_base64',
            'plugin.permissions.confirm_api_key',
            'bot.list',
            'bot.get',
            'bot.create',
            'bot.update',
            'bot.routes.bind',
            'bot.delete',
            'pipeline.list',
            'pipeline.get',
            'pipeline.create',
            'pipeline.update',
            'pipeline.delete',
            'pipeline.copy',
            'task.list',
            'task.get',
            'knowledge_base.list',
            'knowledge_base.get',
            'knowledge_base.create',
            'knowledge_base.update',
            'knowledge_base.delete',
            'knowledge_base.file.list',
            'knowledge_base.file.store',
            'knowledge_base.file.delete',
            'knowledge_base.retrieve',
            'knowledge.base.references',
            'file.document.upload',
            'plugin.install.github',
            'plugin.install.marketplace',
            'plugin.install.local',
            'plugin.upgrade',
            'plugin.restore',
            'plugin.get',
            'plugin.permissions.get',
            'plugin.list',
            'plugin.config.get',
            'plugin.config.update',
            'plugin.logs',
            'plugin.space_upload',
            'plugin.delete',
            'provider.list',
            'provider.get',
            'plugin.webhooks',
            'plugin.webhooks.deliveries',
            'provider.create',
            'provider.update',
            'provider.delete',
            'provider.scan_models',
            'model.llm.list',
            'model.llm.get',
            'model.llm.create',
            'model.llm.update',
            'model.llm.delete',
            'model.llm.test',
            'model.embedding.list',
            'model.embedding.get',
            'model.embedding.create',
            'model.embedding.update',
            'model.embedding.delete',
            'model.embedding.test',
            'model.rerank.list',
            'model.rerank.get',
            'model.rerank.create',
            'model.rerank.update',
            'model.rerank.delete',
            'model.rerank.test',
            'skill.list',
            'skill.get',
            'skill.revision.list',
            'skill.revision.preview',
            'skill.revision.restore',
            'skill.create',
            'skill.update',
            'skill.delete',
            'skill.files.list',
            'skill.files.read',
            'skill.files.write',
            'skill.preview',
            'skill.package.preview',
            'skill.package.publish',
            'skill.install.github',
            'skill.install.upload',
            'mcp_server.list',
            'mcp_server.get',
            'mcp_server.create',
            'mcp_server.update',
            'mcp_server.delete',
            'mcp_server.resources',
            'mcp_server.resource_templates',
            'mcp_server.resource_read',
            'mcp_server.logs',
            'mcp_server.test',
            'schedule.list',
            'schedule.get',
            'schedule.preview',
            'schedule.create',
            'schedule.update',
            'schedule.pause',
            'schedule.resume',
            'schedule.archive',
            'schedule.delete',
            'schedule.trigger',
            'schedule.runs',
            'schedule.run_cancel',
            'knowledge_engine.list',
            'knowledge_engine.creation_schema',
            'knowledge_engine.retrieval_schema',
            'knowledge_parser.list',
            'pipeline.extensions.get',
            'pipeline.extensions.update',
            'pipeline.run',
            'monitoring.messages',
            'monitoring.llm_calls',
            'monitoring.tool_calls',
            'monitoring.embedding_calls',
            'monitoring.sessions',
            'monitoring.errors',
            'monitoring.message_details',
            'monitoring.session_analysis',
            'sandbox.status',
            'sandbox.sessions',
            'sandbox.errors',
            'workspace.sandbox.get',
            'workspace.sandbox.update',
            'workspace.sandbox.reset',
            'workspace.sandbox.check',
            'workspace.sandbox.test',
        ]
    )
    assert all(item == {'supported': True} for item in capabilities['operations'].values())
    assert created['key'] not in await capabilities_response.get_data(as_text=True)

    bearer_response = await client.get(
        '/api/v1/system/context',
        headers={'Authorization': f'Bearer {created["key"]}'},
    )
    assert bearer_response.status_code == 200
    assert (await bearer_response.get_json())['data']['api_key_id'] == created['uuid']

    jwt_response = await client.get(
        '/api/v1/system/context',
        headers={'Authorization': f'Bearer {owner_token}'},
    )
    assert jwt_response.status_code == 401

    await application.persistence_mgr.execute_async(
        sqlalchemy.update(apikey.ApiKey)
        .where(apikey.ApiKey.uuid == created['uuid'])
        .values(expires_at=datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(seconds=1))
    )
    expired_capabilities = await client.get(
        '/api/v1/system/capabilities',
        headers={'X-API-Key': created['key']},
    )
    assert expired_capabilities.status_code == 401

    await application.persistence_mgr.execute_async(
        sqlalchemy.update(apikey.ApiKey).where(apikey.ApiKey.uuid == created['uuid']).values(expires_at=None)
    )
    valid_again = await client.get('/api/v1/system/context', headers={'X-API-Key': created['key']})
    assert valid_again.status_code == 200

    revoke_response = await client.delete(
        f'/api/v1/apikeys/{created["id"]}',
        headers=_auth(owner_token, workspace_uuid),
    )
    assert revoke_response.status_code == 200

    revoked_response = await client.get(
        '/api/v1/system/context',
        headers={'X-API-Key': created['key']},
    )
    assert revoked_response.status_code == 401
    revoked_capabilities = await client.get(
        '/api/v1/system/capabilities',
        headers={'X-API-Key': created['key']},
    )
    assert revoked_capabilities.status_code == 401


async def test_api_key_can_query_tasks_with_public_contract_and_resource_permission(workspace_api):
    application, client, _, owner_token = workspace_api
    task_query = {}
    task_lookup = {}
    fake_task = SimpleNamespace(
        to_public_dict=lambda: {'id': 7, 'status': 'running', 'error': None, 'result': None},
        to_dict=lambda: {'id': 7, 'runtime': {'state': 'PENDING'}},
    )

    def get_tasks_dict(*args, **kwargs):
        task_query.update(kwargs)
        if kwargs.get('public'):
            return {'tasks': []}
        return {'tasks': [], 'id_index': 1}

    def get_task_by_id(*args, **kwargs):
        task_lookup.update(kwargs)
        return fake_task if args and args[0] == 7 else None

    application.task_mgr = SimpleNamespace(
        get_tasks_dict=get_tasks_dict,
        get_task_by_id=get_task_by_id,
    )
    current_response = await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))
    workspace_uuid = (await current_response.get_json())['data']['workspace']['uuid']
    create_response = await client.post(
        '/api/v1/apikeys',
        headers=_auth(owner_token, workspace_uuid),
        json={'name': 'Task reader', 'scopes': ['resource.view']},
    )
    assert create_response.status_code == 200
    key = (await create_response.get_json())['data']['key']['key']

    listing = await client.get('/api/v1/system/tasks', headers={'X-API-Key': key})
    assert listing.status_code == 200
    assert (await listing.get_json())['data'] == {'tasks': []}
    assert task_query['instance_uuid'] == application.workspace_service.instance_uuid
    assert task_query['workspace_uuid'] == workspace_uuid
    assert task_query['placement_generation'] == 1
    assert task_query['public'] is True

    bearer_listing = await client.get('/api/v1/system/tasks', headers=_auth(owner_token, workspace_uuid))
    assert bearer_listing.status_code == 200
    assert (await bearer_listing.get_json())['data'] == {'tasks': [], 'id_index': 1}

    public_task = await client.get('/api/v1/system/tasks/7', headers={'X-API-Key': key})
    assert public_task.status_code == 200
    assert (await public_task.get_json())['data'] == {
        'id': 7,
        'status': 'running',
        'error': None,
        'result': None,
    }
    assert task_lookup == {
        'instance_uuid': application.workspace_service.instance_uuid,
        'workspace_uuid': workspace_uuid,
        'placement_generation': 1,
    }

    legacy_task = await client.get('/api/v1/system/tasks/7', headers=_auth(owner_token, workspace_uuid))
    assert legacy_task.status_code == 200
    assert (await legacy_task.get_json())['data'] == {'id': 7, 'runtime': {'state': 'PENDING'}}

    missing = await client.get('/api/v1/system/tasks/not-an-id', headers={'X-API-Key': key})
    assert missing.status_code == 404

    no_permission_response = await client.post(
        '/api/v1/apikeys',
        headers=_auth(owner_token, workspace_uuid),
        json={'name': 'Task denied', 'scopes': []},
    )
    assert no_permission_response.status_code == 200
    no_permission_key = (await no_permission_response.get_json())['data']['key']['key']
    denied = await client.get('/api/v1/system/tasks', headers={'X-API-Key': no_permission_key})
    assert denied.status_code == 403


async def test_cloud_projection_is_selected_explicitly_and_collaboration_runs_in_core(
    workspace_api,
):
    application, client, engine, owner_token = workspace_api
    application.deployment = SimpleNamespace(mode='cloud')
    owner_uuid = jwt.decode(
        owner_token,
        'workspace-api-secret',
        algorithms=['HS256'],
        audience='langbot-instance:instance-workspace-api',
        issuer='langbot-core',
    )['sub']
    cloud_workspace_uuid = '00000000-0000-0000-0000-000000000777'

    async with engine.begin() as connection:
        await connection.execute(
            sqlalchemy.insert(Workspace).values(
                uuid=cloud_workspace_uuid,
                instance_uuid='instance-workspace-api',
                name='Cloud Team',
                slug='cloud-team',
                type='team',
                status='active',
                source='cloud_projection',
                projection_revision=12,
            )
        )
        await connection.execute(
            sqlalchemy.insert(WorkspaceExecutionState).values(
                workspace_uuid=cloud_workspace_uuid,
                instance_uuid='instance-workspace-api',
                active_generation=12,
                state='active',
                write_fenced=False,
                source='cloud',
                desired_state_revision=12,
            )
        )
        await connection.execute(
            sqlalchemy.insert(WorkspaceMembership).values(
                uuid='00000000-0000-0000-0000-000000000778',
                workspace_uuid=cloud_workspace_uuid,
                account_uuid=owner_uuid,
                role='owner',
                status='active',
                projection_revision=12,
            )
        )

    policy = CloudWorkspacePolicy()
    application.workspace_service.policy = policy
    application.workspace_collaboration_service.policy = policy

    with pytest.raises(ControlPlaneDirectoryRequiredError):
        await application.user_service.create_initial_account(
            'forbidden-cloud-local@example.com',
            'password',
        )

    omitted = await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))
    assert omitted.status_code == 404

    refreshed_token = await client.get('/api/v1/user/check-token', headers=_auth(owner_token))
    assert refreshed_token.status_code == 200
    assert (await refreshed_token.get_json())['data']['token']

    bootstrap_response = await client.get(
        '/api/v1/workspaces/bootstrap',
        headers=_auth(owner_token),
    )
    assert bootstrap_response.status_code == 200
    bootstrap = (await bootstrap_response.get_json())['data']
    singleton_uuid = (await application.workspace_service.get_singleton_workspace()).uuid
    workspace_uuids = [item['workspace']['uuid'] for item in bootstrap['workspaces']]
    assert set(workspace_uuids) == {singleton_uuid, cloud_workspace_uuid}
    repeated = await client.get('/api/v1/workspaces/bootstrap', headers=_auth(owner_token))
    assert [item['workspace']['uuid'] for item in (await repeated.get_json())['data']['workspaces']] == workspace_uuids
    by_uuid = {item['workspace']['uuid']: item for item in bootstrap['workspaces']}
    assert by_uuid[singleton_uuid]['membership']['account_uuid'] == owner_uuid
    assert by_uuid[singleton_uuid]['membership']['email'] == 'owner@example.com'
    assert by_uuid[singleton_uuid]['permissions']
    assert by_uuid[cloud_workspace_uuid]['placement_generation'] == 12

    list_response = await client.get(
        '/api/v1/workspaces',
        headers=_auth(owner_token, singleton_uuid),
    )
    assert list_response.status_code == 200
    assert {workspace['uuid'] for workspace in (await list_response.get_json())['data']['workspaces']} == {
        singleton_uuid,
        cloud_workspace_uuid,
    }

    class PlanResolver:
        async def resolve(self, workspace_uuid: str, *, minimum_revision: int = 0):
            from langbot.pkg.cloud.entitlements import EntitlementSnapshot

            assert workspace_uuid == cloud_workspace_uuid
            return EntitlementSnapshot(
                instance_uuid='instance-workspace-api',
                workspace_uuid=workspace_uuid,
                entitlement_revision=max(12, minimum_revision),
                status='active',
                not_before=1,
                expires_at=4102444800,
                plan_name='free',
                plan_revision=3,
                monthly_bonus_credits=12,
                subscription_started_at=1720000000,
                limits={'bots.max': 2, 'pipelines.max': 3, 'plugins.max': 4, 'knowledge_bases.max': 5},
            )

    application.entitlement_resolver = PlanResolver()
    bootstrap_with_plans = await client.get('/api/v1/workspaces/bootstrap', headers=_auth(owner_token))
    bootstrap_by_uuid = {
        item['workspace']['uuid']: item for item in (await bootstrap_with_plans.get_json())['data']['workspaces']
    }
    assert bootstrap_by_uuid[cloud_workspace_uuid]['plan_name'] == 'free'
    assert bootstrap_by_uuid[singleton_uuid]['plan_name'] is None
    current_response = await client.get(
        '/api/v1/workspaces/current',
        headers=_auth(owner_token, cloud_workspace_uuid),
    )
    assert current_response.status_code == 200
    current = (await current_response.get_json())['data']
    assert current['workspace']['uuid'] == cloud_workspace_uuid
    assert current['workspace']['source'] == 'cloud_projection'
    assert current['placement_generation'] == 12
    assert current['plan_name'] == 'free'
    assert current['limitation']['max_bots'] == 2
    assert current['current_plan']['subscription_started_at'] == 1720000000
    assert current['current_plan']['revision'] == 3
    assert current['current_plan']['monthly_bonus_credits'] == 12
    assert current['current_plan']['limits']['bots.max'] == 2

    create_workspace = await client.post(
        '/api/v1/workspaces',
        headers=_auth(owner_token, cloud_workspace_uuid),
        json={'name': 'Not in Core'},
    )
    assert create_workspace.status_code == 409
    assert (await create_workspace.get_json())['code'] == 'control_plane_required'

    create_invitation = await client.post(
        f'/api/v1/workspaces/{cloud_workspace_uuid}/invitations',
        headers=_auth(owner_token, cloud_workspace_uuid),
        json={'email': 'member@example.com', 'role': 'viewer'},
    )
    assert create_invitation.status_code == 200
    created_invitation = (await create_invitation.get_json())['data']
    assert created_invitation['invitation']['workspace_uuid'] == cloud_workspace_uuid
    assert created_invitation['link'].startswith('https://langbot.example/invitations/accept#token=lbi_')
    assert created_invitation['delivery'] == {'status': 'link_only', 'provider': None}

    accept_response = await client.post(
        '/api/v1/invitations/accept',
        headers=_auth(owner_token, cloud_workspace_uuid),
        json={'token': created_invitation['token']},
    )
    assert accept_response.status_code == 400
    assert (await accept_response.get_json())['code'] == 'invitation_email_mismatch'

    registration_response = await client.post(
        '/api/v1/invitations/accept',
        json={
            'token': created_invitation['token'],
            'registration': {'email': 'member@example.com', 'password': 'member-password'},
        },
    )
    assert registration_response.status_code == 401
    assert (await registration_response.get_json())['code'] == 'account_exists_login_required'


async def test_account_bootstrap_does_not_disclose_non_member_workspaces(workspace_api):
    application, client, engine, owner_token = workspace_api
    foreign_workspace_uuid = '00000000-0000-0000-0000-000000000880'

    async with engine.begin() as connection:
        await connection.execute(
            sqlalchemy.insert(Workspace).values(
                uuid=foreign_workspace_uuid,
                instance_uuid='instance-workspace-api',
                name='Foreign Team',
                slug='foreign-team',
                type='team',
                status='active',
                source='cloud_projection',
                projection_revision=1,
            )
        )
        await connection.execute(
            sqlalchemy.insert(WorkspaceExecutionState).values(
                workspace_uuid=foreign_workspace_uuid,
                instance_uuid='instance-workspace-api',
                active_generation=1,
                state='active',
                write_fenced=False,
                source='cloud',
                desired_state_revision=1,
            )
        )

    policy = CloudWorkspacePolicy()
    application.workspace_service.policy = policy
    application.workspace_collaboration_service.policy = policy

    response = await client.get('/api/v1/workspaces/bootstrap', headers=_auth(owner_token))
    assert response.status_code == 200
    workspace_uuids = {item['workspace']['uuid'] for item in (await response.get_json())['data']['workspaces']}
    assert foreign_workspace_uuid not in workspace_uuids

    current = await client.get(
        '/api/v1/workspaces/current',
        headers=_auth(owner_token, foreign_workspace_uuid),
    )
    assert current.status_code == 404
    assert (await current.get_json())['code'] == 'resource_not_found'


@pytest.mark.parametrize('login', ['password', 'space'])
async def test_initial_owner_seeds_regional_settings_once(new_workspace_api, login):
    from langbot.pkg.i18n.workspace import get_workspace_language, get_workspace_timezone_setting

    ap, client, _ = new_workspace_api
    ws = (await ap.workspace_service.get_singleton_workspace()).uuid
    assert await get_workspace_language(ap, ws) == 'en_US'
    assert await get_workspace_timezone_setting(ap, ws) is None

    async def register(locale, zone):
        headers = {'X-LangBot-Language': locale, 'X-Workspace-Id': 'untrusted-selector'}
        if login == 'password':
            return await client.post(
                '/api/v1/user/init',
                json={'user': 'owner@example.com', 'password': 'local-only', 'timezone': zone},
                headers=headers,
            )
        ap.space_service = SimpleNamespace(
            exchange_oauth_code=AsyncMock(return_value={'access_token': 'test', 'refresh_token': 'test'}),
            get_user_info_raw=AsyncMock(return_value={'account': {'uuid': 'owner', 'email': 'owner@example.com'}}),
        )
        ap.provider_service = SimpleNamespace(update_space_model_provider_api_keys=AsyncMock())
        return await client.post(
            '/api/v1/user/space/callback',
            json={'code': 'v4_test', 'state': await ap.user_service.issue_space_oauth_state('login'), 'timezone': zone},
            headers=headers,
        )

    assert (await (await register('zh-Hant', 'Asia/Taipei')).get_json())['code'] == 0
    assert await get_workspace_language(ap, ws) == 'zh_Hant'
    assert await get_workspace_timezone_setting(ap, ws) == 'Asia/Taipei'
    repeated = await register('ja-JP', 'Asia/Tokyo')
    assert ((await repeated.get_json())['code'] == 0) == (login == 'space')
    assert await get_workspace_language(ap, ws, refresh=True) == 'zh_Hant'
    assert await get_workspace_timezone_setting(ap, ws, refresh=True) == 'Asia/Taipei'


async def test_invalid_initial_hints_keep_english_and_utc(new_workspace_api):
    from langbot.pkg.i18n.workspace import get_workspace_language, get_workspace_timezone_setting

    ap, client, _ = new_workspace_api
    result = await client.post(
        '/api/v1/user/init',
        headers={'X-LangBot-Language': 'unsupported'},
        json={'user': 'owner@example.com', 'password': 'local-only', 'timezone': 'Invalid/Zone'},
    )
    assert (await result.get_json())['code'] == 0
    ws = (await ap.workspace_service.get_singleton_workspace()).uuid
    assert await get_workspace_language(ap, ws) == 'en_US'
    assert await get_workspace_timezone_setting(ap, ws) is None


async def test_workspace_language_persists_and_controls_api_errors(workspace_api):
    from langbot.pkg.i18n.workspace import get_workspace_language, set_workspace_language

    application, client, engine, owner_token = workspace_api
    current = await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))
    current = (await current.get_json())['data']
    workspace_uuid = current['workspace']['uuid']
    owner_uuid = current['membership']['account_uuid']
    headers = {**_auth(owner_token, workspace_uuid), 'X-LangBot-Language': 'ja-JP'}
    initial = await client.get('/api/v1/workspaces/current/language', headers=headers)
    assert (await initial.get_json())['data']['language'] == 'en_US'

    updated = await client.put('/api/v1/workspaces/current/language', headers=headers, json={'language': 'zh_Hans'})
    assert updated.status_code == 200
    assert await get_workspace_language(application, workspace_uuid) == 'zh_Hans'
    restarted = SimpleNamespace(persistence_mgr=application.persistence_mgr)
    assert await get_workspace_language(restarted, workspace_uuid) == 'zh_Hans'

    invalid = await client.put('/api/v1/workspaces/current/language', headers=headers, json={'language': '../bad'})
    assert invalid.status_code == 400
    assert await get_workspace_language(application, workspace_uuid, refresh=True) == 'zh_Hans'

    # A second Workspace has independent persisted metadata and cache entries.
    async with engine.begin() as connection:
        await connection.execute(
            sqlalchemy.insert(Workspace).values(
                uuid='language-other',
                instance_uuid='instance-workspace-api',
                name='Other',
                slug='language-other',
                source='cloud_projection',
                type='team',
            )
        )
    await set_workspace_language(application, 'language-other', 'es_ES')
    assert await get_workspace_language(application, 'language-other') == 'es_ES'
    assert await get_workspace_language(application, workspace_uuid) == 'zh_Hans'

    # Read-only members can inspect the setting but cannot modify it. The
    # verified Workspace setting wins over the browser language hint.
    async with engine.begin() as connection:
        await connection.execute(
            sqlalchemy.update(WorkspaceMembership)
            .where(
                WorkspaceMembership.workspace_uuid == workspace_uuid,
                WorkspaceMembership.account_uuid == owner_uuid,
            )
            .values(role='viewer')
        )
    denied = await client.put('/api/v1/workspaces/current/language', headers=headers, json={'language': 'ja_JP'})
    assert denied.status_code == 403
    assert (await denied.get_json())['msg'] == '没有执行此操作的权限'
    visible = await client.get('/api/v1/workspaces/current/language', headers=headers)
    assert visible.status_code == 200
    assert (await visible.get_json())['data']['language'] == 'zh_Hans'

    # An untrusted selector never causes us to read another tenant's language.
    unauthorized = await client.get('/api/v1/workspaces/current/language', headers=_auth(owner_token, 'language-other'))
    assert unauthorized.status_code in (403, 404)


@pytest.mark.skipif(
    'backend' not in BoxSpec.model_fields,
    reason='requires in-tree Box SDK',
)
async def test_workspace_sandbox_setting_routes_new_boxes_and_preserves_old(workspace_api, tmp_path):
    from langbot.pkg.box.service import BoxService
    from langbot.pkg.box.runner import RunnerBoxService
    from langbot.pkg.box.settings import get_backend
    from langbot.pkg.api.http.context import ExecutionContext
    from langbot_plugin.box.runtime import BoxRuntime
    from langbot_plugin.box.models import BoxHostMountMode, BoxSpec
    from tests.utils.box import FakeBackend, InProcessBoxRuntimeClient

    application, client, engine, owner_token = workspace_api
    current = (await (await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))).get_json())['data']
    workspace_uuid = current['workspace']['uuid']
    headers = _auth(owner_token, workspace_uuid)
    docker, e2b = FakeBackend(application.logger), FakeBackend(application.logger)
    docker.name, e2b.name = 'docker', 'e2b'
    # The remote provider owns its filesystem regardless of its display name.
    e2b.uses_runtime_directory = False
    runtime = BoxRuntime(application.logger, backends=[docker, e2b], session_ttl_sec=0, data_dir=tmp_path / 'identity')
    runtime._box_config = {'backend': 'docker'}

    class Client(InProcessBoxRuntimeClient):
        async def get_backends(self, *, refresh=False, **options):
            return await self._runtime.get_backends(refresh=refresh)

    application.instance_config.data['box'] = {}
    box = BoxService(application, client=Client(application.logger, runtime))
    application.box_service = box
    await box.initialize()
    binding = await application.workspace_service.get_execution_binding(workspace_uuid)
    context = ExecutionContext(
        instance_uuid=binding.instance_uuid,
        workspace_uuid=workspace_uuid,
        placement_generation=binding.placement_generation,
    )
    runner = RunnerBoxService(box)
    try:
        initial = await client.get('/api/v1/workspaces/current/sandbox?refresh=true', headers=headers)
        assert initial.status_code == 200
        assert (await initial.get_json())['data']['effective_backend'] == 'docker'
        old_query = SimpleNamespace(variables={}, _sandbox_backend=await box.resolve_workspace_backend(context))
        old = await runner.acquire(context, {'reuse_key': 'shared'}, old_query)
        await runner.bind(context, old_query, 'old-run', old['id'])

        saved = await client.put('/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'e2b'})
        assert saved.status_code == 200
        assert await get_backend(SimpleNamespace(persistence_mgr=application.persistence_mgr), workspace_uuid) == 'e2b'
        new_query = SimpleNamespace(variables={}, _sandbox_backend=await box.resolve_workspace_backend(context))
        new = await runner.acquire(context, {'reuse_key': 'shared'}, new_query)
        await runner.bind(context, new_query, 'new-run', new['id'])
        assert old['id'] != new['id']
        assert docker.start_specs[0].host_path is not None
        assert e2b.start_specs[0].host_path is None
        assert e2b.start_specs[0].host_path_mode == BoxHostMountMode.NONE
        assert old_query._box_binding.spec['backend'] == 'docker'
        assert new_query._box_binding.spec['backend'] == 'e2b'
        for query, expected in [(old_query, 'docker'), (new_query, 'e2b')]:
            info = runtime.get_session(query._box_binding.session_id)
            spec = BoxSpec.model_validate(
                {
                    **{key: value for key, value in info.items() if key in BoxSpec.model_fields},
                    'backend': expected,
                    'cmd': 'still-running',
                }
            )
            assert (await runtime.execute(spec, action_context=box._action_context(context))).backend_name == expected
        assert (await box.get_status(context))['backend']['name'] == 'e2b'

        unavailable = await client.put(
            '/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'nsjail'}
        )
        invalid = await client.put('/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'host'})
        assert unavailable.status_code == invalid.status_code == 400
        assert await get_backend(application, workspace_uuid) == 'e2b'
        reset = await client.delete('/api/v1/workspaces/current/sandbox', headers=headers)
        assert reset.status_code == 200
        assert (await reset.get_json())['data'] == {'reset': True}
        visible = await client.get('/api/v1/workspaces/current/sandbox', headers=headers)
        assert (await visible.get_json())['data']['effective_backend'] == 'docker'
        assert await get_backend(application, workspace_uuid) is None
        assert new_query._box_binding.spec['backend'] == 'e2b'
        assert runtime.get_session(new_query._box_binding.session_id) is not None
        async with engine.begin() as connection:
            await connection.execute(
                sqlalchemy.update(WorkspaceMembership)
                .where(
                    WorkspaceMembership.workspace_uuid == workspace_uuid,
                    WorkspaceMembership.account_uuid == current['membership']['account_uuid'],
                )
                .values(role='viewer')
            )
        assert (await client.get('/api/v1/workspaces/current/sandbox', headers=headers)).status_code == 200
        assert (await client.delete('/api/v1/workspaces/current/sandbox', headers=headers)).status_code == 403
        probe = await client.post(
            '/api/v1/workspaces/current/sandbox/test', headers=headers, json={'backend': 'opensandbox'}
        )
        assert probe.status_code == 403
        assert (
            await client.put('/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'docker'})
        ).status_code == 403
    finally:
        await box.shutdown()


@pytest.mark.skipif('backend' not in BoxSpec.model_fields, reason='requires in-tree Box SDK')
async def test_workspace_e2b_drafts_are_private_and_only_saved_after_confirmation(workspace_api):
    from langbot.pkg.box.service import BoxService
    from langbot.pkg.box.settings import get_settings

    ap, client, engine, token = workspace_api
    current = (await (await client.get('/api/v1/workspaces/current', headers=_auth(token))).get_json())['data']
    ws = current['workspace']['uuid']
    headers = _auth(token, ws)
    key = 'workspace-private-key-for-test'
    draft = {
        'api_url': 'http://api.example.test:3000',
        'sandbox_url': 'http://sandbox.example.test:3001',
        'api_key': key,
        'template': 'base',
    }
    observed = []

    async def probe(*, refresh=False, e2b_config=None, **options):
        observed.append(e2b_config.model_dump() if e2b_config is not None else None)
        available = e2b_config is not None and e2b_config.api_key == key
        return [
            {'name': 'docker', 'available': True, 'reason': None},
            {'name': 'e2b', 'available': available, 'reason': None if available else 'authentication_failed'},
            {'name': 'nsjail', 'available': False, 'reason': 'nsjail_missing'},
        ]

    rpc = _network_stub_client(
        get_backends=AsyncMock(side_effect=probe),
        get_backend_info=AsyncMock(return_value={'name': 'docker', 'available': True}),
    )
    box = BoxService(ap, client=rpc)
    box._available = True
    ap.box_service = box
    checked = await client.post('/api/v1/workspaces/current/sandbox/check', headers=headers, json={'e2b': draft})
    assert checked.status_code == 200
    assert key not in await checked.get_data(as_text=True)
    assert (await get_settings(ap, ws)) == {'backend': None, 'e2b': None, 'e2b_source': None, 'limits': None}
    saved = await client.put(
        '/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'e2b', 'e2b': draft}
    )
    assert saved.status_code == 200
    assert key not in await saved.get_data(as_text=True)
    stored = await get_settings(ap, ws)
    assert stored['backend'] == 'e2b' and stored['e2b']['config'] == draft
    assert stored['e2b_source'] == 'workspace'
    assert observed[-1] == stored['e2b']['config']
    visible = await client.get('/api/v1/workspaces/current/sandbox', headers=headers)
    public = (await visible.get_json())['data']['e2b']
    assert public['api_key_configured'] and 'api_key' not in public
    assert key not in await visible.get_data(as_text=True)

    bad = {**draft, 'api_key': 'invalid-new-key'}
    checked = await client.post('/api/v1/workspaces/current/sandbox/check', headers=headers, json={'e2b': bad})
    assert checked.status_code == 200
    assert (
        next(item for item in (await checked.get_json())['data']['backends'] if item['name'] == 'e2b')['reason']
        == 'authentication_failed'
    )
    refused = await client.put(
        '/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'e2b', 'e2b': bad}
    )
    assert refused.status_code == 400
    assert await get_settings(ap, ws) == stored

    changed_url = {**draft, 'api_key': '', 'api_url': 'http://different.example.test'}
    calls = len(observed)
    refused = await client.post('/api/v1/workspaces/current/sandbox/check', headers=headers, json={'e2b': changed_url})
    assert refused.status_code == 400 and len(observed) == calls
    assert key not in await refused.get_data(as_text=True)
    keep_key = {**draft, 'api_key': '', 'template': 'python'}
    saved = await client.put(
        '/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'e2b', 'e2b': keep_key}
    )
    assert saved.status_code == 200
    newer = await get_settings(ap, ws)
    assert newer['e2b']['config']['api_key'] == key
    assert newer['e2b']['revision'] != stored['e2b']['revision']
    async with engine.begin() as connection:
        await connection.execute(
            sqlalchemy.update(WorkspaceMembership)
            .where(
                WorkspaceMembership.workspace_uuid == ws,
                WorkspaceMembership.account_uuid == current['membership']['account_uuid'],
            )
            .values(role='viewer')
        )
    assert (
        await client.post('/api/v1/workspaces/current/sandbox/check', headers=headers, json={'e2b': draft})
    ).status_code == 403
    assert (
        await client.put('/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'docker'})
    ).status_code == 403
    assert (await client.get('/api/v1/workspaces/current/sandbox', headers=headers)).status_code == 200


@pytest.mark.skipif('backend' not in BoxSpec.model_fields, reason='requires in-tree Box SDK')
@pytest.mark.asyncio
async def test_workspace_limits_and_explicit_test_run_are_separate(workspace_api):
    from langbot.pkg.box.service import BoxService
    from langbot.pkg.box.settings import get_settings
    from langbot.pkg.api.http.context import ExecutionContext
    from langbot.pkg.box.runner import RunnerBoxService

    ap, http, _, token = workspace_api
    current = (await (await http.get('/api/v1/workspaces/current', headers=_auth(token))).get_json())['data']
    ws = current['workspace']['uuid']
    headers = _auth(token, ws)
    common = dict.fromkeys(('timeout_sec', 'idle_ttl_sec', 'max_sessions'), True)
    local = {**common, **dict.fromkeys(('cpus', 'memory_mb', 'pids_limit', 'workspace_quota_mb'), True)}
    calls = []

    async def probe(**options):
        calls.append(options)
        return [
            {'name': 'docker', 'available': True, 'reason': None, 'limit_capabilities': local},
            {
                'name': 'e2b',
                'available': True,
                'reason': None,
                'template_validation': 'unsupported',
                'limit_capabilities': common,
            },
        ]

    rpc = _network_stub_client(
        get_backends=AsyncMock(side_effect=probe), get_backend_info=AsyncMock(return_value={'name': 'docker'})
    )
    ap.box_service = box = BoxService(ap, client=rpc)
    box._available = True
    limits = {'timeout_sec': 2, 'idle_ttl_sec': 60, 'max_sessions': 2, 'cpus': 0.5, 'memory_mb': 64, 'pids_limit': 16}
    response = await http.put(
        '/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'docker', 'limits': limits}
    )
    assert response.status_code == 200, await response.get_json()
    saved_data = (await response.get_json())['data']
    assert saved_data['limits'] == limits
    assert saved_data['limit_caps'] == {}
    assert not any(call.get('validate_e2b_template') for call in calls)
    stored = await get_settings(ap, ws)
    for invalid in ({'timeout_sec': 0}, {'max_sessions': True}, {'max_sessions': 1025}, {'unknown': 1}):
        response = await http.put(
            '/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'docker', 'limits': invalid}
        )
        assert response.status_code == 400, await response.get_json()
        assert await get_settings(ap, ws) == stored
    ap.instance_config.data.setdefault('box', {})['workspace_limit_caps'] = {'cpus': 8}
    try:
        capped_view = (await (await http.get('/api/v1/workspaces/current/sandbox', headers=headers)).get_json())['data']
        assert capped_view['limit_caps'] == {'cpus': 8}
        response = await http.put(
            '/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'docker', 'limits': {'cpus': 999}}
        )
        assert response.status_code == 400, await response.get_json()
        assert await get_settings(ap, ws) == stored
    finally:
        ap.instance_config.data['box'].pop('workspace_limit_caps', None)
    response = await http.put(
        '/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'e2b', 'limits': {'memory_mb': 64}}
    )
    assert response.status_code == 400
    assert await get_settings(ap, ws) == stored
    response = await http.put('/api/v1/workspaces/current/sandbox', headers=headers, json={'backend': 'e2b'})
    assert response.status_code == 400  # Existing unsupported Docker limits must also be checked.
    assert await get_settings(ap, ws) == stored
    binding = await ap.workspace_service.get_execution_binding(ws)
    context = ExecutionContext(
        instance_uuid=binding.instance_uuid, workspace_uuid=ws, placement_generation=binding.placement_generation
    )
    old = await box.resolve_workspace_selection(context)
    payload = {'session_id': 'snapshot', 'timeout_sec': 90}
    before = box._workspace_backend_payload(payload, old)
    assert before['timeout_sec'] == 2 and before['workspace_max_sessions'] == 2
    assert before['cpus'] == 0.5 and before['idle_ttl_sec'] == 60
    response = await http.put(
        '/api/v1/workspaces/current/sandbox',
        headers=headers,
        json={'backend': 'docker', 'limits': {'timeout_sec': 1, 'max_sessions': 1}},
    )
    assert response.status_code == 200
    again = box._workspace_backend_payload(payload, old)
    after = box._workspace_backend_payload(payload, await box.resolve_workspace_selection(context))
    assert before == again and after['session_id'] != before['session_id']
    assert after['timeout_sec'] == 1 and after['workspace_max_sessions'] == 1
    rpc.get_sessions = AsyncMock(return_value=[{'session_id': before['session_id'], 'backend_name': 'docker'}])
    query = SimpleNamespace(
        _sandbox_backend='docker',
        _sandbox_e2b_config={},
        _sandbox_limits=(await box.resolve_workspace_selection(context))['limits'],
    )
    with pytest.raises(Exception, match='workspace limits'):
        await RunnerBoxService(box).bind(context, query, 'new-run', before['session_id'])
    calls.clear()
    assert (await http.post('/api/v1/workspaces/current/sandbox/check', headers=headers, json={})).status_code == 200
    assert not any(call.get('validate_e2b_template') for call in calls)
    calls.clear()
    assert (await http.post('/api/v1/workspaces/current/sandbox/test', headers=headers, json={})).status_code == 200
    assert calls[0]['validate_e2b_template'] is True
    calls.clear()
    for extra in ({'e2b': {'api_key': 'private-draft-key'}}, {'e2b_source': 'workspace'}):
        response = await http.post(
            '/api/v1/workspaces/current/sandbox/test', headers=headers, json={'backend': 'opensandbox', **extra}
        )
        assert response.status_code == 400
        assert 'private-draft-key' not in await response.get_data(as_text=True)
    assert not calls
    assert await get_settings(ap, ws) != stored  # Only the confirmed limits update changed metadata.


async def test_workspace_sandbox_requires_supported_sdk_without_exposing_draft(workspace_api, monkeypatch):
    from langbot.pkg.box.service import BoxService
    from langbot.pkg.box import service

    ap, http, _, token = workspace_api
    ap.box_service = BoxService(ap, client=_network_stub_client())
    monkeypatch.setattr(service, 'BoxSpec', SimpleNamespace(model_fields={}))
    response = await http.post(
        '/api/v1/workspaces/current/sandbox/check', headers=_auth(token), json={'e2b': {'api_key': 'private-draft-key'}}
    )
    assert response.status_code == 400
    text = await response.get_data(as_text=True)
    assert 'upgraded Box SDK' in text and 'private-draft-key' not in text
    current = (await (await http.get('/api/v1/workspaces/current', headers=_auth(token))).get_json())['data']
    from langbot.pkg.api.http.context import ExecutionContext

    selection = await ap.box_service.resolve_workspace_selection(
        ExecutionContext(
            instance_uuid='instance-workspace-api', workspace_uuid=current['workspace']['uuid'], placement_generation=1
        )
    )
    assert selection.backend is None
    assert selection['e2b'] == {}
    assert selection['limits'] == {}


async def test_cloud_invitation_preview_hides_identity_and_requires_signed_in_account(workspace_api):
    application, client, engine, owner_token = workspace_api
    current = (await (await client.get('/api/v1/workspaces/current', headers=_auth(owner_token))).get_json())['data']
    workspace_uuid = current['workspace']['uuid']
    invite_response = await client.post(
        f'/api/v1/workspaces/{workspace_uuid}/invitations',
        headers=_auth(owner_token, workspace_uuid),
        json={'email': 'cloud-member@example.com', 'role': 'viewer'},
    )
    assert invite_response.status_code == 200
    invitation_token = (await invite_response.get_json())['data']['token']
    from sqlalchemy.ext.asyncio import AsyncSession

    async with AsyncSession(engine, expire_on_commit=False) as session, session.begin():
        session.add(application.user_service._new_account('cloud-member@example.com', 'unused-hash'))
    member = await application.user_service.get_user_by_email('cloud-member@example.com')
    member_token = await application.user_service.generate_jwt_token(member)

    application.deployment = SimpleNamespace(mode='cloud')

    inspect_response = await client.post('/api/v1/invitations/inspect', json={'token': invitation_token})
    assert inspect_response.status_code == 200
    inspected = (await inspect_response.get_json())['data']
    assert inspected['invitation'] == {
        'masked_email': 'c***@example.com',
        'role': 'viewer',
        'status': 'pending',
        'expires_at': inspected['invitation']['expires_at'],
    }
    assert inspected['workspace'] == {'name': current['workspace']['name'], 'slug': current['workspace']['slug']}
    assert 'cloud-member@example.com' not in json.dumps(inspected)
    assert workspace_uuid not in json.dumps(inspected)

    anonymous = await client.post(
        '/api/v1/invitations/accept',
        json={
            'token': invitation_token,
            'registration': {'email': 'cloud-member@example.com', 'password': 'cloud-member-password'},
        },
    )
    assert anonymous.status_code == 401
    assert (await anonymous.get_json())['code'] == 'account_exists_login_required'

    wrong_account = await client.post(
        '/api/v1/invitations/accept',
        headers={'Authorization': f'Bearer {owner_token}'},
        json={'token': invitation_token},
    )
    assert (await wrong_account.get_json())['code'] == 'invitation_email_mismatch'

    class PlanResolver:
        async def resolve(self, resolved_workspace_uuid: str, *, minimum_revision: int = 0):
            from langbot.pkg.cloud.entitlements import EntitlementSnapshot

            return EntitlementSnapshot(
                instance_uuid='instance-workspace-api',
                workspace_uuid=resolved_workspace_uuid,
                entitlement_revision=max(1, minimum_revision),
                status='active',
                not_before=1,
                expires_at=4102444800,
                plan_name='team',
                plan_revision=1,
                monthly_bonus_credits=0,
                subscription_started_at=1720000000,
                limits={
                    'bots.max': 2,
                    'pipelines.max': 3,
                    'plugins.max': 4,
                    'knowledge_bases.max': 5,
                    'members.max': 5,
                },
            )

    application.entitlement_resolver = PlanResolver()
    accepted = await client.post(
        '/api/v1/invitations/accept',
        headers={'Authorization': f'Bearer {member_token}'},
        json={'token': invitation_token},
    )
    assert accepted.status_code == 200, await accepted.get_json()
    assert (await accepted.get_json())['data']['workspace_uuid'] == workspace_uuid
