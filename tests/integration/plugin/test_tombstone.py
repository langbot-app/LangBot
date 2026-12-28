import asyncio
import datetime
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.bstorage import BinaryStorage
from langbot.pkg.entity.persistence.mcp import MCPServer
from langbot.pkg.entity.persistence.operation_log import WorkspaceOperationLog
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.persistence.plugin_idle import touch
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceMembership, WorkspaceMessageUsageDaily
from langbot.pkg.notification.email import EmailSendResult, EmailService
from langbot.pkg.plugin import tombstone
from langbot.pkg.operation_trace.service import WorkspaceSettingsService


# The persisted guard key is part of the inter-Core cleanup contract.
RESTORING_PREFIX = 'plugins.idle.restoring.'


@asynccontextmanager
async def idle_workspace(tmp_path, mode='oss', postgres=False):
    url = (
        os.getenv('TEST_TOMBSTONE_EMPTY_POSTGRES_URL')
        if postgres
        else f'sqlite+aiosqlite:///{tmp_path / "roundtrip.db"}'
    )
    if not url:
        pytest.skip('Requires disposable empty PostgreSQL database')
    engine = create_async_engine(url)
    tables = (
        User,
        WorkspaceMetadata,
        Workspace,
        WorkspaceMembership,
        WorkspaceMessageUsageDaily,
        PluginSetting,
        MCPServer,
        BinaryStorage,
        WorkspaceOperationLog,
    )
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda conn: Base.metadata.create_all(conn, tables=[model.__table__ for model in tables])
        )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction(scope):
        async with sessions.begin() as session:
            yield SimpleNamespace(session=session, execute=session.execute, get_db_engine=lambda: engine)

    limits = {'plugins.max': 2}
    app = SimpleNamespace(
        workspace_settings_service=WorkspaceSettingsService,
        persistence_mgr=SimpleNamespace(tenant_uow=transaction),
        deployment=SimpleNamespace(mode=mode),
        entitlement_resolver=SimpleNamespace(
            resolve=AsyncMock(return_value=SimpleNamespace(limits=limits, limit=limits.__getitem__))
        ),
        instance_config=SimpleNamespace(data={'plugin': {'tombstone': {'enabled': True}}}),
        plugin_connector=SimpleNamespace(
            validate_workspace_context=AsyncMock(),
            _synchronize_workspace=AsyncMock(),
            _wait_for_installed_plugin_ready=AsyncMock(),
        ),
    )
    scope = 'workspace-test'
    execution = SimpleNamespace(workspace_uuid=scope)
    old = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(days=4)
    async with sessions.begin() as session:
        session.add(Workspace(uuid=scope, instance_uuid='instance', name='Test', slug='test', created_at=old))
        await session.flush()
        for name in ('shared', 'dedicated'):
            session.add(
                PluginSetting(
                    workspace_uuid=scope,
                    plugin_author='test',
                    plugin_name=name,
                    config={'answer': 42},
                    artifact_digest='a' * 64,
                    permission_grants={'storage': True},
                    created_at=old,
                )
            )
        session.add(
            BinaryStorage(
                workspace_uuid=scope,
                unique_key='test',
                key='test',
                owner_type='plugin',
                owner='test/dedicated',
                value=b'saved',
            )
        )

    try:
        yield app, execution, sessions, limits, old
    finally:
        if postgres:  # Cases share one disposable database.
            async with engine.begin() as connection:
                await connection.run_sync(
                    lambda conn: Base.metadata.drop_all(conn, tables=[model.__table__ for model in tables])
                )
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(('mode', 'postgres'), [('cloud', False), ('oss', False), ('oss', True)])
async def test_idle_workspace_round_trip(tmp_path, mode, postgres):
    async with idle_workspace(tmp_path, mode, postgres) as (app, execution, sessions, limits, old):
        scope = execution.workspace_uuid
        transaction = app.persistence_mgr.tenant_uow
        config = app.instance_config.data['plugin']['tombstone']
        config['enabled'] = False
        assert (await tombstone.info(app, scope))['policy'] is None
        assert await tombstone.sweep_one(app, execution, dry_run=False) == 0
        config['enabled'] = True
        if mode == 'cloud':
            assert await tombstone.sweep_one(app, execution, dry_run=False) == 0
        limits['plugins.idle_tombstone_days'] = 3
        assert await tombstone.sweep_one(app, execution, dry_run=True) == 2
        app.plugin_connector._synchronize_workspace.assert_not_awaited()
        async with transaction(scope) as uow:
            await touch(uow, scope, datetime.datetime.now(datetime.UTC).replace(tzinfo=None))
        assert await tombstone.sweep_one(app, execution, dry_run=False) == 0
        async with transaction(scope) as uow:
            await touch(uow, scope, old, throttle=False)
            # A crashed restore must not defer cleanup indefinitely.
            uow.session.add(
                WorkspaceMetadata(workspace_uuid=scope, key=RESTORING_PREFIX + 'abandoned', value=old.isoformat())
            )
        assert await tombstone.sweep_one(app, execution, dry_run=True) == 2
        assert await tombstone.sweep_one(app, execution, dry_run=False) == 2
        assert await tombstone.tombstoned_count(app, scope) == 2
        before = tombstone.stats_snapshot(app)
        assert (await tombstone.info(app, scope))['notice_at']
        assert (await tombstone.info(app, scope, dismiss=True))['notice_at'] is None
        limits['plugins.max'] = 1
        app.instance_config.data['system'] = {'limitation': {'max_extensions': 1}}
        with pytest.raises(ValueError, match='Maximum number'):
            await tombstone.restore(app, execution)

        async def assert_no_guard():
            async with sessions.begin() as session:
                keys = (await session.scalars(sa.select(WorkspaceMetadata.key))).all()
                assert not any(key.startswith(RESTORING_PREFIX) for key in keys)

        await assert_no_guard()
        app.plugin_connector._wait_for_installed_plugin_ready.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await tombstone.restore(app, execution, ('test', 'dedicated'))
        assert await tombstone.tombstoned_count(app, scope) == 2
        assert (await tombstone.info(app, scope))['policy']['last_active_at'] == old.isoformat() + 'Z'
        await assert_no_guard()
        limits['plugins.max'] = 2
        app.instance_config.data['system']['limitation'].clear()

        # An overlapping failed restore must not clear the first task's
        # protection or reset the idle clock while the first task is waiting.
        async def sweep_during_restore(author, name, _context):
            if name == 'shared':
                raise RuntimeError('startup failed')
            with pytest.raises(RuntimeError, match='startup failed'):
                await tombstone.restore(app, execution, (author, 'shared'))
            assert (await tombstone.info(app, scope))['policy']['last_active_at'] == old.isoformat() + 'Z'
            assert await tombstone.sweep_one(app, execution, dry_run=True) == 0
            assert await tombstone.sweep_one(app, execution, dry_run=False) == 0

        app.plugin_connector._wait_for_installed_plugin_ready.side_effect = sweep_during_restore
        await tombstone.restore(app, execution, ('test', 'dedicated'))
        await assert_no_guard()
        assert await tombstone.tombstoned_count(app, scope) == 1
        app.plugin_connector._wait_for_installed_plugin_ready.side_effect = None
        await tombstone.restore(app, execution)
        await assert_no_guard()
        after = tombstone.stats_snapshot(app)
        assert after['enabled'] is True and after['sweep_interval_seconds'] == tombstone.SWEEP_INTERVAL_SECONDS
        assert after['restore_rejected'] - before['restore_rejected'] == 1
        assert after['restores'] - before['restores'] == 2
        assert after['restored_installations'] - before['restored_installations'] == 2
        assert after['last_restore_at']
        assert await tombstone.tombstoned_count(app, scope) == 0
        assert await tombstone.sweep_one(app, execution, dry_run=True) == 0
        async with sessions.begin() as session:
            assert (await session.scalars(sa.select(BinaryStorage.value))).one() == b'saved'
            assert (await session.scalars(sa.select(WorkspaceOperationLog.principal_type))).one() == 'system'
            for row in await session.scalars(sa.select(PluginSetting)):
                # One failed or cancelled attempt (+2), then a successful restore.
                assert row.tombstoned_at is None and row.enabled and row.runtime_revision == 5
                assert row.config == {'answer': 42} and row.permission_grants == {'storage': True}
                assert row.artifact_digest == 'a' * 64


@pytest.mark.asyncio
async def test_sweep_rechecks_activity_when_policy_snapshot_is_stale(tmp_path, monkeypatch):
    async with idle_workspace(tmp_path) as (app, execution, _, _, _):
        policy = tombstone.policy

        async def record_activity_after_snapshot(ap, scope, workspace, uow):
            snapshot = await policy(ap, scope, workspace, uow)
            await touch(uow, scope, datetime.datetime.now(datetime.UTC).replace(tzinfo=None))
            return snapshot

        monkeypatch.setattr(tombstone, 'policy', record_activity_after_snapshot)
        assert await tombstone.sweep_one(app, execution, dry_run=False) == 0
        assert await tombstone.tombstoned_count(app, execution.workspace_uuid) == 0
        app.plugin_connector._synchronize_workspace.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_renewal_cannot_recreate_a_released_guard(tmp_path):
    from langbot.pkg.persistence.plugin_idle import update_restore_guard

    async with idle_workspace(tmp_path) as (app, execution, sessions, _, _):
        scope = execution.workspace_uuid
        key = RESTORING_PREFIX + 'reclaimed'
        async with app.persistence_mgr.tenant_uow(scope) as uow:
            with pytest.raises(RuntimeError, match='restore guard'):
                await update_restore_guard(uow, scope, key, expires=tombstone._guard_expiry())
        async with sessions.begin() as session:
            assert await session.scalar(sa.select(WorkspaceMetadata.key).where(WorkspaceMetadata.key == key)) is None


@pytest.mark.asyncio
async def test_pending_batch_restore_survives_a_concurrent_idle_sweep(tmp_path):
    async with idle_workspace(tmp_path) as (app, execution, _, _, _):
        assert await tombstone.sweep_one(app, execution, dry_run=False) == 2
        pending, ready = asyncio.Event(), asyncio.Event()

        async def wait_for_ready(*args):
            pending.set()
            await ready.wait()

        app.plugin_connector._wait_for_installed_plugin_ready.side_effect = wait_for_ready
        async with asyncio.timeout(5):
            restore = asyncio.create_task(tombstone.restore(app, execution))
            try:
                await pending.wait()
                swept = await tombstone.sweep_one(app, execution, dry_run=False)
            finally:
                ready.set()
                await restore
        assert swept == 0
        assert await tombstone.tombstoned_count(app, execution.workspace_uuid) == 0
        assert app.plugin_connector._wait_for_installed_plugin_ready.await_count == 2


@pytest.mark.asyncio
async def test_restore_cannot_claim_success_after_a_sweep_reclaims_its_guard(tmp_path):
    async with idle_workspace(tmp_path) as (app, execution, sessions, _, old):
        assert await tombstone.sweep_one(app, execution, dry_run=False) == 2

        async def reclaim(*args):
            async with sessions.begin() as session:
                await session.execute(
                    sa.update(WorkspaceMetadata)
                    .where(WorkspaceMetadata.key.startswith(RESTORING_PREFIX))
                    .values(value=old.isoformat())
                )
            assert await tombstone.sweep_one(app, execution, dry_run=False) == 1

        app.plugin_connector._wait_for_installed_plugin_ready.side_effect = reclaim
        with pytest.raises(RuntimeError, match='restore guard'):
            await tombstone.restore(app, execution, ('test', 'dedicated'))
        assert await tombstone.tombstoned_count(app, execution.workspace_uuid) == 2
        policy = (await tombstone.info(app, execution.workspace_uuid))['policy']
        assert policy['last_active_at'] == old.isoformat() + 'Z'


@pytest.mark.asyncio
async def test_waiting_restore_renews_its_guard(tmp_path, monkeypatch):
    async with idle_workspace(tmp_path) as (app, execution, sessions, _, _):
        assert await tombstone.sweep_one(app, execution, dry_run=False) == 2
        monkeypatch.setattr(tombstone, 'RESTORE_RENEW_SECONDS', 0.02)

        async def expiry():
            async with sessions.begin() as session:
                return await session.scalar(
                    sa.select(WorkspaceMetadata.value).where(WorkspaceMetadata.key.startswith(RESTORING_PREFIX))
                )

        async def wait_for_renewal(*args):
            first = await expiry()
            async with asyncio.timeout(3):
                while await expiry() == first:
                    await asyncio.sleep(0.01)
            assert await expiry() > first
            assert await tombstone.sweep_one(app, execution, dry_run=False) == 0

        app.plugin_connector._wait_for_installed_plugin_ready.side_effect = wait_for_renewal
        await tombstone.restore(app, execution, ('test', 'dedicated'))
        assert await expiry() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('committed', [False, True])
async def test_restore_completion_error_compensates_only_before_commit(tmp_path, committed):
    async with idle_workspace(tmp_path) as (app, execution, sessions, _, old):
        scope = execution.workspace_uuid
        assert await tombstone.sweep_one(app, execution, dry_run=False) == 2
        transaction = app.persistence_mgr.tenant_uow
        error = RuntimeError('completion transaction failed')
        app.plugin_connector._synchronize_workspace.reset_mock()

        @asynccontextmanager
        async def fail_completion(workspace):
            app.persistence_mgr.tenant_uow = transaction
            async with transaction(workspace) as uow:
                yield uow
                if not committed:
                    raise error
            # Closing a session can fail after the transaction is durable.
            raise error

        async def on_ready(*args):
            app.persistence_mgr.tenant_uow = fail_completion

        app.plugin_connector._wait_for_installed_plugin_ready.side_effect = on_ready
        with pytest.raises(RuntimeError) as raised:
            await tombstone.restore(app, execution)
        assert raised.value is error
        assert await tombstone.tombstoned_count(app, scope) == (0 if committed else 2)
        assert app.plugin_connector._synchronize_workspace.await_count == (1 if committed else 2)
        info = await tombstone.info(app, scope)
        assert (info['notice_at'] is None) == committed
        assert (info['policy']['last_active_at'] != old.isoformat() + 'Z') == committed
        async with sessions.begin() as session:
            guard = sa.select(WorkspaceMetadata.key).where(WorkspaceMetadata.key.startswith(RESTORING_PREFIX))
            assert await session.scalar(guard) is None


@pytest.mark.asyncio
async def test_failed_rollback_sync_preserves_cancellation(tmp_path):
    async with idle_workspace(tmp_path) as (app, execution, _, _, _):
        assert await tombstone.sweep_one(app, execution, dry_run=False) == 2
        app.plugin_connector._synchronize_workspace.side_effect = [None, RuntimeError('reconcile failed')]
        app.plugin_connector._wait_for_installed_plugin_ready.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await tombstone.restore(app, execution, ('test', 'dedicated'))
        assert 'reconcile failed' in cancelled.value.__notes__[0]
        assert await tombstone.tombstoned_count(app, execution.workspace_uuid) == 2


@pytest.mark.asyncio
async def test_sweep_loop_records_last_sweep(monkeypatch):
    bindings = ['ws-a', 'ws-b', 'ws-c']
    results = {'ws-a': (2, 2), 'ws-b': (0, 1), 'ws-c': RuntimeError('boom')}

    async def fake_sweep(ap, binding, *, dry_run):
        result = results[binding]
        if isinstance(result, Exception):
            raise result
        return result

    async def stop(_seconds):
        raise asyncio.CancelledError

    app = SimpleNamespace(
        logger=SimpleNamespace(info=lambda *a: None, warning=lambda *a: None, exception=lambda *a: None),
        instance_config=SimpleNamespace(data={'plugin': {'tombstone': {'enabled': True, 'dry_run': False}}}),
        deployment=SimpleNamespace(mode='cloud'),
        workspace_service=SimpleNamespace(list_active_execution_bindings=AsyncMock(return_value=bindings)),
    )
    monkeypatch.setattr(tombstone, '_sweep_and_count', fake_sweep)
    monkeypatch.setattr(tombstone.asyncio, 'sleep', stop)
    before = tombstone.stats_snapshot(app)

    with pytest.raises(asyncio.CancelledError):
        await tombstone.sweep_loop(app)

    after = tombstone.stats_snapshot(app)
    assert after['sweeps'] == before['sweeps'] + 1
    assert after['tombstoned_total'] == before['tombstoned_total'] + 2
    last = after['last_sweep']
    assert last['workspaces_scanned'] == 3 and last['workspaces_hit'] == 1 and last['installations'] == 2
    assert last['failures'] == 1 and last['tombstoned_installations'] == 3 and last['workspaces_with_tombstones'] == 2
    assert last['dry_run'] is False and last['duration_ms'] >= 0


@pytest.mark.asyncio
@pytest.mark.parametrize('postgres', [False, True])
async def test_idle_unload_emails_the_owner_once_per_idle_period(tmp_path, monkeypatch, postgres):
    sent = []
    outcome = {'status': 'failed'}

    async def send(self, *, to, subject, text, html, purpose='email'):
        sent.append((to, subject, text, html))
        return EmailSendResult(status=outcome['status'], provider='resend')

    monkeypatch.setattr(EmailService, 'capability', lambda self: {'enabled': True, 'provider': 'resend'})
    monkeypatch.setattr(EmailService, 'send', send)
    async with idle_workspace(tmp_path, 'cloud', postgres) as (app, execution, sessions, limits, old):
        scope = execution.workspace_uuid
        app.logger = SimpleNamespace(warning=lambda *args: pytest.fail(str(args)))
        app.plugin_connector._execution_from_binding = lambda binding: binding
        app.deployment.instance_uuid = 'instance'
        languages = AsyncMock(return_value={'owner': 'zh_Hans'})
        app.cloud_owner_languages = SimpleNamespace(fetch_owner_languages=languages)
        app.workspace_service = SimpleNamespace(get_workspace=AsyncMock(return_value=SimpleNamespace(name='Shop <1>')))
        app.instance_config.data['workspace'] = {'invitations': {'public_web_url': 'https://cloud.example'}}
        async with sessions.begin() as session:
            for account, role in (('owner', 'owner'), ('member', 'developer')):
                email = f'{account}@example.com'
                session.add(User(uuid=account, user=email, normalized_email=email, password=''))
                await session.flush()
                session.add(
                    WorkspaceMembership(
                        uuid=f'm-{account}', workspace_uuid=scope, account_uuid=account, role=role, status='active'
                    )
                )

        async def sweep(dry_run=False):
            await tombstone._sweep_and_count(app, execution, dry_run=dry_run)

        # Paid plans have no idle limit, and a dry run changes nothing.
        await sweep()
        limits['plugins.idle_tombstone_days'] = 3
        await sweep(dry_run=True)
        assert sent == []

        # A failed delivery is retried by the next sweep; a delivered one is not repeated.
        await sweep()
        assert len(sent) == 1
        # Never guess the language: an unreachable Space defers the email.
        languages.side_effect = RuntimeError('space down')
        app.logger = SimpleNamespace(warning=lambda *args: None)
        await sweep()
        assert len(sent) == 1
        languages.side_effect = None
        outcome['status'] = 'sent'
        await asyncio.gather(sweep(), sweep()) if postgres else await sweep()
        await sweep()
        assert len(sent) == 2
        languages.assert_awaited_with('instance', scope)
        to, subject, text, html = sent[-1]
        assert to == ['owner@example.com']
        assert subject == '[LangBot] 工作区「Shop <1>」不活跃，插件已卸载' and 'Plugins' not in text
        assert f'https://cloud.example/home/extensions?workspace={scope}' in text
        assert f'step=subscription&workspace={scope}' in text and '连续 3 天' in text
        assert 'Shop &lt;1&gt;' in html and 'Shop <1>' not in html

        # A plugin installed in the same idle period is unloaded without another email.
        async with sessions.begin() as session:
            session.add(
                PluginSetting(workspace_uuid=scope, plugin_author='test', plugin_name='late', config={}, created_at=old)
            )
        await sweep()
        assert await tombstone.tombstoned_count(app, scope) == 3
        assert len(sent) == 2

        # Restoring starts a new period, which gets its own email.
        limits['plugins.max'] = 5
        await tombstone.restore(app, execution)
        await sweep()
        assert len(sent) == 2
        real_policy = tombstone.policy

        async def expired(ap, workspace_uuid, workspace, uow):
            days, active, _ = await real_policy(ap, workspace_uuid, workspace, uow)
            return days, active, active

        monkeypatch.setattr(tombstone, 'policy', expired)
        languages.return_value = {'owner': 'ja_JP'}
        outcome['status'] = 'failed'
        await sweep()
        assert len(sent) == 3 and sent[-1][1].startswith('[LangBot] Shop <1> のプラグイン')

        # An upgrade before the retry cancels the queued email.
        monkeypatch.setattr(tombstone, 'policy', AsyncMock(return_value=None))
        await sweep()
        monkeypatch.setattr(tombstone, 'policy', expired)
        await sweep()
        assert len(sent) == 3

        # An undeliverable email is dropped once the retry window has passed.
        stale = (datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(hours=25)).isoformat()
        async with sessions.begin() as session:
            await session.execute(
                sa.update(WorkspaceMetadata)
                .where(WorkspaceMetadata.key == 'plugins.idle.email')
                .values(value=f'pending:{stale}')
            )
        await sweep()
        await sweep()
        assert len(sent) == 3


@pytest.mark.asyncio
async def test_self_hosted_idle_unload_queues_no_email(tmp_path):
    async with idle_workspace(tmp_path, 'oss') as (app, execution, sessions, _, _):
        app.plugin_connector._execution_from_binding = lambda binding: binding
        assert await tombstone._sweep_and_count(app, execution, dry_run=False) == (2, 2)
        async with sessions.begin() as session:
            keys = (await session.scalars(sa.select(WorkspaceMetadata.key))).all()
        assert 'plugins.idle.email' not in keys


def test_idle_email_uses_the_configured_workspace_language():
    from langbot.pkg.cloud.idle_notice import render_idle_notice_email

    subject, text, html = render_idle_notice_email(
        workspace='客服', plugins=2, days=3, language='zh_Hans', restore_url=None, upgrade_url=None
    )
    assert subject == '[LangBot] 工作区「客服」不活跃，插件已卸载'
    assert '订阅 Plus' in text and 'Plugins' not in text and '<a ' not in html
