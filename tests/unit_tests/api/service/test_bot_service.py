"""
Unit tests for BotService.

Tests bot CRUD operations with mocked persistence and runtime managers.

Source: src/langbot/pkg/api/http/service/bot.py
"""

from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from types import SimpleNamespace
import hashlib
import hmac
import json
import sqlalchemy
import uuid

from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


pytestmark = pytest.mark.asyncio

WORKSPACE_UUID = 'workspace-a'


def _create_mock_bot(
    bot_uuid: str = None,
    name: str = 'Test Bot',
    description: str = 'Test Description',
    adapter: str = 'telegram',
    adapter_config: dict = None,
    enable: bool = True,
    use_pipeline_uuid: str = None,
    use_pipeline_name: str = None,
) -> Mock:
    """Helper to create mock Bot entity."""
    bot = Mock(spec=Bot)
    bot.uuid = bot_uuid or str(uuid.uuid4())
    bot.name = name
    bot.description = description
    bot.adapter = adapter
    bot.adapter_config = adapter_config or {'token': 'test_token'}
    bot.enable = enable
    bot.use_pipeline_uuid = use_pipeline_uuid
    bot.use_pipeline_name = use_pipeline_name
    bot.pipeline_routing_rules = []
    return bot


def _create_mock_result(items: list = None, first_item=None):
    """Create mock result object for persistence queries."""
    result = Mock()
    result.all = Mock(return_value=items or [])
    result.first = Mock(return_value=first_item)
    return result


def _set_discovered_adapters(ap, *webhook_adapters: str) -> None:
    components = [
        SimpleNamespace(
            metadata=SimpleNamespace(name=adapter_name),
            spec={'config': [{'name': 'webhook', 'type': 'webhook-url'}]},
        )
        for adapter_name in webhook_adapters
    ]
    ap.discover = SimpleNamespace(get_components_by_kind=Mock(return_value=components))


class TestBotServiceGetBots:
    """Tests for get_bots method."""

    async def test_get_bots_empty_list(self):
        """Returns empty list when no bots exist."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()
        mock_result = _create_mock_result([])
        ap.persistence_mgr.execute_async = AsyncMock(return_value=mock_result)
        ap.persistence_mgr.serialize_model = Mock(
            side_effect=lambda model_cls, entity, masked_columns=None: {
                'uuid': entity.uuid,
                'name': entity.name,
                'adapter': entity.adapter,
            }
        )

        service = BotService(ap)

        # Execute
        result = await service.get_bots(
            WORKSPACE_UUID,
        )

        # Verify
        assert result == []

    async def test_get_bots_returns_list_with_secrets(self):
        """Returns bot list including adapter_config by default."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()

        bot1 = _create_mock_bot(bot_uuid='uuid-1', name='Bot 1')
        bot2 = _create_mock_bot(bot_uuid='uuid-2', name='Bot 2')

        mock_result = _create_mock_result([bot1, bot2])
        ap.persistence_mgr.execute_async = AsyncMock(return_value=mock_result)
        ap.persistence_mgr.serialize_model = Mock(
            side_effect=lambda model_cls, entity, masked_columns=None: {
                'uuid': entity.uuid,
                'name': entity.name,
                'adapter': entity.adapter,
                'adapter_config': entity.adapter_config if 'adapter_config' not in (masked_columns or []) else None,
            }
        )

        service = BotService(ap)

        # Execute
        result = await service.get_bots(WORKSPACE_UUID, include_secret=True)

        # Verify
        assert len(result) == 2
        assert result[0]['name'] == 'Bot 1'
        assert result[0]['adapter_config'] is not None

    async def test_get_bots_masks_secrets(self):
        """Returns bot list without adapter_config when include_secret=False."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()

        bot1 = _create_mock_bot(bot_uuid='uuid-1', name='Bot 1')

        mock_result = _create_mock_result([bot1])
        ap.persistence_mgr.execute_async = AsyncMock(return_value=mock_result)
        ap.persistence_mgr.serialize_model = Mock(
            side_effect=lambda model_cls, entity, masked_columns=None: {
                'uuid': entity.uuid,
                'name': entity.name,
                'adapter': entity.adapter,
                'adapter_config': entity.adapter_config if 'adapter_config' not in (masked_columns or []) else None,
            }
        )

        service = BotService(ap)

        # Execute
        result = await service.get_bots(WORKSPACE_UUID, include_secret=False)

        # Verify - adapter_config should be masked
        assert result[0]['adapter_config'] is None


class TestBotServiceGetBot:
    """Tests for get_bot method."""

    async def test_get_bot_by_uuid_found(self):
        """Returns bot when found by UUID."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()

        bot = _create_mock_bot(bot_uuid='test-uuid', name='Found Bot')
        mock_result = _create_mock_result(first_item=bot)
        ap.persistence_mgr.execute_async = AsyncMock(return_value=mock_result)
        ap.persistence_mgr.serialize_model = Mock(
            return_value={
                'uuid': 'test-uuid',
                'name': 'Found Bot',
                'adapter': 'telegram',
            }
        )

        service = BotService(ap)

        # Execute
        result = await service.get_bot(WORKSPACE_UUID, 'test-uuid')

        # Verify
        assert result is not None
        assert result['uuid'] == 'test-uuid'
        assert result['name'] == 'Found Bot'
        statement = ap.persistence_mgr.execute_async.await_args.args[0]
        assert statement.whereclause.compare(
            sqlalchemy.and_(Bot.uuid == 'test-uuid', Bot.workspace_uuid == WORKSPACE_UUID)
        )
        ap.persistence_mgr.serialize_model.assert_called_once_with(Bot, bot, ['adapter_config'])

    async def test_get_bot_by_uuid_not_found(self):
        """Returns None when bot not found."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()

        mock_result = _create_mock_result(first_item=None)
        ap.persistence_mgr.execute_async = AsyncMock(return_value=mock_result)

        service = BotService(ap)

        # Execute
        result = await service.get_bot(WORKSPACE_UUID, 'nonexistent-uuid')

        # Verify
        assert result is None


class TestBotServiceGetRuntimeBotInfo:
    """Tests for get_runtime_bot_info method."""

    async def test_get_runtime_bot_info_bot_not_found_raises(self):
        """Raises Exception when bot not found."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()

        mock_result = _create_mock_result(first_item=None)
        ap.persistence_mgr.execute_async = AsyncMock(return_value=mock_result)

        service = BotService(ap)

        # Mock get_bot to return None
        service.get_bot = AsyncMock(return_value=None)

        # Execute & Verify
        with pytest.raises(Exception, match='Bot not found'):
            await service.get_runtime_bot_info(WORKSPACE_UUID, 'nonexistent-uuid')

    async def test_get_runtime_bot_info_returns_webhook_for_wecom(self):
        """Returns webhook URL for wecom adapter."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {
            'api': {
                'webhook_prefix': 'http://127.0.0.1:5300',
                'extra_webhook_prefix': 'http://extra.example.com',
            }
        }
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=None)
        _set_discovered_adapters(ap, 'wecom')

        bot_data = {
            'uuid': 'wecom-uuid',
            'name': 'WeCom Bot',
            'adapter': 'wecom',
            'adapter_config': {'token': 'test'},
        }

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value=bot_data)

        # Execute
        result = await service.get_runtime_bot_info(WORKSPACE_UUID, 'wecom-uuid')

        # Verify
        assert result['adapter_runtime_values']['webhook_url'] == '/bots/wecom-uuid'
        assert result['adapter_runtime_values']['webhook_full_url'] == 'http://127.0.0.1:5300/bots/wecom-uuid'

    async def test_get_runtime_bot_info_returns_webhook_for_http_bot(self):
        ap = SimpleNamespace(
            instance_config=SimpleNamespace(data={'api': {'webhook_prefix': 'https://bot.example.com'}}),
            platform_mgr=SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=None)),
        )
        _set_discovered_adapters(ap, 'http_bot')
        service = BotService(ap)
        service.get_bot = AsyncMock(
            return_value={
                'uuid': 'http-bot-uuid',
                'name': 'HTTP Bot',
                'adapter': 'http_bot',
                'adapter_config': {},
            }
        )

        result = await service.get_runtime_bot_info(WORKSPACE_UUID, 'http-bot-uuid')

        assert result['adapter_runtime_values']['webhook_full_url'] == ('https://bot.example.com/bots/http-bot-uuid')

    async def test_get_runtime_bot_info_no_webhook_for_telegram(self):
        """Returns no webhook URL for non-webhook adapters like telegram."""
        # Setup
        ap = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {'api': {}}
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=None)
        _set_discovered_adapters(ap)

        bot_data = {
            'uuid': 'telegram-uuid',
            'name': 'Telegram Bot',
            'adapter': 'telegram',
            'adapter_config': {'token': 'test'},
        }

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value=bot_data)

        # Execute
        result = await service.get_runtime_bot_info(WORKSPACE_UUID, 'telegram-uuid')

        # Verify - no webhook for telegram
        assert result['adapter_runtime_values']['webhook_url'] is None
        assert result['adapter_runtime_values']['webhook_full_url'] is None

    async def test_get_runtime_bot_info_with_runtime_bot(self):
        """Returns bot_account_id when runtime bot exists."""
        # Setup
        ap = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {'api': {}}
        ap.platform_mgr = SimpleNamespace()
        _set_discovered_adapters(ap)

        # Mock runtime bot with adapter
        runtime_bot = SimpleNamespace()
        runtime_bot.adapter = SimpleNamespace()
        runtime_bot.adapter.bot_account_id = 'runtime-account-123'
        runtime_bot.adapter_status = 'retrying'
        runtime_bot.last_adapter_error = 'TimeoutError: pool busy'
        ap.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=runtime_bot)

        bot_data = {
            'uuid': 'runtime-uuid',
            'name': 'Runtime Bot',
            'adapter': 'telegram',
            'adapter_config': {},
        }

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value=bot_data)

        # Execute
        result = await service.get_runtime_bot_info(WORKSPACE_UUID, 'runtime-uuid')

        # Verify
        assert result['adapter_runtime_values']['bot_account_id'] == 'runtime-account-123'
        assert result['adapter_runtime_values']['status'] == 'retrying'
        assert result['adapter_runtime_values']['last_error'] == 'TimeoutError: pool busy'


class TestBotServiceCreateBot:
    """Tests for create_bot method."""

    async def test_create_bot_max_limit_reached_raises(self):
        """Raises ValueError when max_bots limit reached."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {'system': {'limitation': {'max_bots': 2}}}
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.load_bot = AsyncMock()

        # Mock get_bots to return 2 bots already
        bot1 = _create_mock_bot(bot_uuid='uuid-1')
        bot2 = _create_mock_bot(bot_uuid='uuid-2')
        mock_result = _create_mock_result([bot1, bot2])
        ap.persistence_mgr.execute_async = AsyncMock(return_value=mock_result)
        ap.persistence_mgr.serialize_model = Mock(
            return_value={'uuid': 'uuid-1', 'name': 'Bot 1', 'adapter': 'telegram'}
        )

        ap.pipeline_service = SimpleNamespace(get_pipelines=AsyncMock(return_value=[{'uuid': 'default-pipeline'}]))
        service = BotService(ap)

        # Execute & Verify
        with pytest.raises(ValueError, match='Maximum number of bots'):
            await service.create_bot(WORKSPACE_UUID, {'name': 'New Bot', 'adapter': 'aiocqhttp', 'adapter_config': {}})
        assert all(not call.args[0].is_insert for call in ap.persistence_mgr.execute_async.await_args_list)
        ap.platform_mgr.load_bot.assert_not_awaited()

    @pytest.mark.usefixtures('statement_only_routes')
    async def test_create_bot_no_limit(self):
        """Creates bot without limit check when max_bots=-1."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {
            'system': {
                'limitation': {
                    'max_bots': -1  # No limit
                }
            }
        }
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.load_bot = AsyncMock()

        # Mock pipeline query
        pipeline_result = Mock()
        pipeline_result.first = Mock(return_value=None)
        # Mock bot query after insert
        bot_result = Mock()
        bot_result.first = Mock(return_value=_create_mock_bot())

        call_count = 0

        async def mock_execute(query):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return Mock()  # Insert; there is no legacy pipeline lookup
            return bot_result  # Get bot

        ap.persistence_mgr.execute_async = AsyncMock(side_effect=mock_execute)
        ap.persistence_mgr.serialize_model = Mock(
            return_value={'uuid': 'new-uuid', 'name': 'New Bot', 'adapter': 'telegram', 'enable': False}
        )

        ap.pipeline_service = SimpleNamespace(get_pipelines=AsyncMock(return_value=[{'uuid': 'default-pipeline'}]))
        service = BotService(ap)

        # Execute
        bot_uuid = await service.create_bot(
            WORKSPACE_UUID, {'name': 'New Bot', 'adapter': 'telegram', 'adapter_config': {}}
        )

        # Verify
        assert bot_uuid is not None
        assert uuid.UUID(bot_uuid).version == 4
        statement = ap.persistence_mgr.execute_async.await_args_list[0].args[0]
        assert statement.is_insert
        assert statement.table.name == Bot.__tablename__
        values = statement.compile().params
        expected = {
            'uuid': bot_uuid,
            'workspace_uuid': WORKSPACE_UUID,
            'name': 'New Bot',
            'adapter': 'telegram',
            'adapter_config': {},
            'plugin_processors': [],
        }
        assert {key: values.get(key) for key in expected} == expected
        assert len(values['event_bindings']) == 2
        assert all(b['target_uuid'] == 'default-pipeline' for b in values['event_bindings'])
        assert values['event_bindings'][1]['filters'][-1] == {'field': 'is_at_bot', 'operator': 'eq', 'value': True}
        ap.platform_mgr.load_bot.assert_not_awaited()

    @pytest.mark.usefixtures('statement_only_routes')
    async def test_create_bot_scopes_insert_without_legacy_pipeline_fields(self):
        """Creates a Workspace-owned Bot without restoring removed pipeline columns."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()
        ap.instance_config = SimpleNamespace()
        ap.instance_config.data = {'system': {'limitation': {'max_bots': -1}}}
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.load_bot = AsyncMock()

        # Mock bot after insert
        bot_result = Mock()
        bot_result.first = Mock(return_value=_create_mock_bot())

        call_count = 0

        async def mock_execute(query):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return Mock()  # Insert
            return bot_result  # Get bot

        ap.persistence_mgr.execute_async = AsyncMock(side_effect=mock_execute)
        ap.persistence_mgr.serialize_model = Mock(
            return_value={
                'uuid': 'new-uuid',
                'name': 'New Bot',
                'adapter': 'telegram',
            }
        )

        ap.pipeline_service = SimpleNamespace(get_pipelines=AsyncMock(return_value=[{'uuid': 'default-pipeline'}]))
        service = BotService(ap)

        # Execute
        bot_data = {'name': 'New Bot', 'adapter': 'telegram', 'adapter_config': {}}
        bot_uuid = await service.create_bot(WORKSPACE_UUID, bot_data)

        # The service owns a copy and cannot mutate caller input while adding tenant data.
        assert bot_data == {'name': 'New Bot', 'adapter': 'telegram', 'adapter_config': {}}
        insert_statement = ap.persistence_mgr.execute_async.await_args_list[0].args[0]
        insert_values = insert_statement.compile().params
        assert insert_values['workspace_uuid'] == WORKSPACE_UUID
        assert 'use_pipeline_uuid' not in insert_values
        assert 'use_pipeline_name' not in insert_values
        assert bot_uuid is not None  # Verify UUID was returned

    async def test_failed_apply_keeps_bot_saved_visible_and_retryable(self, tmp_path):
        """A saved UUID remains editable after create/update runtime failures."""
        from sqlalchemy.ext.asyncio import create_async_engine

        from langbot.pkg.api.http.service.bot_errors import BotApplyError
        from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
        from langbot.pkg.entity.persistence.user import User
        from langbot.pkg.entity.persistence.workspace import Workspace
        from langbot.pkg.persistence.mgr import PersistenceManager

        engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "bots.db"}')
        runtime_bot = SimpleNamespace(enable=True, run=AsyncMock())
        ap = SimpleNamespace(
            instance_config=SimpleNamespace(data={'system': {'limitation': {'max_bots': -1}}}),
            platform_mgr=SimpleNamespace(
                prepare_adapter=AsyncMock(),
                load_bot=AsyncMock(
                    side_effect=[
                        RuntimeError('Invalid token: original-secret'),
                        RuntimeError('Invalid token: corrected-secret'),
                        runtime_bot,
                    ]
                ),
                remove_bot=AsyncMock(),
            ),
            sess_mgr=SimpleNamespace(session_list=[]),
        )
        ap.persistence_mgr = PersistenceManager(ap)
        ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
        ap.pipeline_service = SimpleNamespace(get_pipelines=AsyncMock(return_value=[{'uuid': 'default-pipeline'}]))
        service = BotService(ap)
        try:
            async with engine.begin() as connection:
                await connection.execute(sqlalchemy.text('PRAGMA foreign_keys=ON'))
                await connection.run_sync(User.__table__.create)
                await connection.run_sync(Workspace.__table__.create)
                await connection.run_sync(Bot.__table__.create)
                await connection.run_sync(LegacyPipeline.__table__.create)
                await connection.execute(
                    sqlalchemy.insert(Workspace).values(
                        uuid=WORKSPACE_UUID, instance_uuid='instance-a', name='Test', slug='test'
                    )
                )
                await connection.execute(
                    sqlalchemy.insert(LegacyPipeline).values(
                        uuid='default-pipeline',
                        workspace_uuid=WORKSPACE_UUID,
                        name='Default',
                        description='',
                        stages=[],
                        config={},
                        for_version='4.11',
                    )
                )

            with pytest.raises(BotApplyError) as create_error:
                await service.create_bot(
                    WORKSPACE_UUID,
                    {
                        'name': 'Saved bot',
                        'description': 'Editable after an adapter failure',
                        'adapter': 'telegram',
                        'adapter_config': {'token': 'original-secret'},
                        'enable': True,
                    },
                )

            bot_uuid = create_error.value.bot_uuid
            assert str(uuid.UUID(bot_uuid)) == bot_uuid
            assert 'original-secret' not in str(create_error.value)
            assert 'Invalid token' in str(create_error.value)
            saved = await service.get_bot(WORKSPACE_UUID, bot_uuid, include_secret=True)
            assert saved['uuid'] == bot_uuid
            assert saved['adapter_config'] == {'token': 'original-secret'}
            assert await service.get_bot('workspace-b', bot_uuid) is None
            assert [bot['uuid'] for bot in await service.get_bots(WORKSPACE_UUID)] == [bot_uuid]

            with pytest.raises(BotApplyError) as update_error:
                await service.update_bot(WORKSPACE_UUID, bot_uuid, {'adapter_config': {'token': 'corrected-secret'}})
            assert update_error.value.bot_uuid == bot_uuid
            assert 'corrected-secret' not in str(update_error.value)
            saved = await service.get_bot(WORKSPACE_UUID, bot_uuid, include_secret=True)
            assert saved['adapter_config'] == {'token': 'corrected-secret'}

            await service.update_bot(WORKSPACE_UUID, bot_uuid, {'adapter_config': {'token': 'working-token'}})
            saved = await service.get_bot(WORKSPACE_UUID, bot_uuid, include_secret=True)
            assert saved['adapter_config'] == {'token': 'working-token'}
            assert [bot['uuid'] for bot in await service.get_bots(WORKSPACE_UUID)] == [bot_uuid]
            async with engine.connect() as connection:
                assert await connection.scalar(sqlalchemy.select(sqlalchemy.func.count()).select_from(Bot)) == 1
            assert ap.platform_mgr.load_bot.await_count == 3
            assert {call.args[1]['uuid'] for call in ap.platform_mgr.load_bot.await_args_list} == {bot_uuid}
            runtime_bot.run.assert_awaited_once()
        finally:
            await engine.dispose()


class TestBotServiceUpdateBot:
    """Tests for update_bot method."""

    async def test_update_bot_removes_uuid_from_data(self):
        """Does not persist caller-provided uuid in update payload."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.remove_bot = AsyncMock()
        ap.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=None)

        # Mock pipeline query - not updating pipeline
        ap.persistence_mgr.execute_async = AsyncMock()
        ap.sess_mgr = SimpleNamespace()
        ap.sess_mgr.session_list = []

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value={'uuid': 'test-uuid', 'name': 'Updated'})

        # Create mock runtime bot
        runtime_bot = SimpleNamespace()
        runtime_bot.enable = False
        ap.platform_mgr.load_bot = AsyncMock(return_value=runtime_bot)

        # Execute
        update_data = {'uuid': 'should-be-removed', 'name': 'Updated Name'}
        await service.update_bot(WORKSPACE_UUID, 'test-uuid', update_data)

        update_params = ap.persistence_mgr.execute_async.await_args_list[0].args[0].compile().params
        assert update_params['name'] == 'Updated Name'
        assert 'should-be-removed' not in update_params.values()

    async def test_update_bot_ignores_removed_pipeline_fields(self):
        """Legacy pipeline fields cannot be written through the current Bot API."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()

        ap.persistence_mgr.execute_async = AsyncMock(return_value=Mock())
        ap.platform_mgr = SimpleNamespace(
            get_bot_by_uuid=AsyncMock(return_value=None),
            remove_bot=AsyncMock(),
            load_bot=AsyncMock(return_value=SimpleNamespace(enable=False)),
        )
        ap.sess_mgr = SimpleNamespace(session_list=[])

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value={'uuid': 'test-uuid'})

        await service.update_bot(
            WORKSPACE_UUID,
            'test-uuid',
            {
                'name': 'Updated',
                'use_pipeline_uuid': 'nonexistent-pipeline',
                'use_pipeline_name': 'forged-name',
            },
        )

        update_params = ap.persistence_mgr.execute_async.await_args.args[0].compile().params
        assert update_params['name'] == 'Updated'
        assert 'use_pipeline_uuid' not in update_params
        assert 'use_pipeline_name' not in update_params

    async def test_basic_info_update_does_not_restart_platform_adapter(self):
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace(execute_async=AsyncMock(return_value=SimpleNamespace(rowcount=1)))
        runtime_entity = SimpleNamespace(name='Old name', description='Old description')
        runtime_bot = SimpleNamespace(bot_entity=runtime_entity)
        ap.platform_mgr = SimpleNamespace(
            get_bot_by_uuid=AsyncMock(return_value=runtime_bot),
            remove_bot=AsyncMock(),
            load_bot=AsyncMock(),
        )

        service = BotService(ap)
        await service.update_bot(
            WORKSPACE_UUID,
            'test-uuid',
            {'name': 'New name', 'description': 'New description'},
        )

        assert runtime_entity.name == 'New name'
        assert runtime_entity.description == 'New description'
        ap.platform_mgr.remove_bot.assert_not_awaited()
        ap.platform_mgr.load_bot.assert_not_awaited()


class TestBotServiceDeleteBot:
    """Tests for delete_bot method."""

    async def test_delete_bot_calls_remove_and_delete(self):
        """Calls both platform_mgr.remove_bot and persistence delete."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()
        ap.persistence_mgr.execute_async = AsyncMock()
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.remove_bot = AsyncMock()

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value={'uuid': 'bot-uuid'})

        # Execute
        await service.delete_bot(WORKSPACE_UUID, 'test-uuid')

        # Verify
        ap.platform_mgr.remove_bot.assert_awaited_once_with(WORKSPACE_UUID, 'test-uuid')
        ap.persistence_mgr.execute_async.assert_awaited_once()
        statement = ap.persistence_mgr.execute_async.await_args.args[0]
        assert statement.is_delete
        assert statement.table.name == Bot.__tablename__
        assert statement.whereclause.compare(
            sqlalchemy.and_(Bot.uuid == 'test-uuid', Bot.workspace_uuid == WORKSPACE_UUID)
        )

    async def test_delete_bot_nonexistent_uuid(self):
        """A missing persisted Bot is rejected before removing its runtime."""
        # Setup
        ap = SimpleNamespace()
        ap.persistence_mgr = SimpleNamespace()
        ap.persistence_mgr.execute_async = AsyncMock(return_value=SimpleNamespace(rowcount=0))
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.remove_bot = AsyncMock()

        service = BotService(ap)
        with pytest.raises(WorkspaceNotFoundError, match='Bot not found'):
            await service.delete_bot(WORKSPACE_UUID, 'nonexistent-uuid')
        ap.platform_mgr.remove_bot.assert_not_awaited()


class TestBotServiceListEventLogs:
    """Tests for list_event_logs method."""

    async def test_list_event_logs_inactive_bot_returns_empty(self):
        """A saved bot without an active runtime has no event logs."""
        # Setup
        ap = SimpleNamespace()
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=None)

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value={'uuid': 'nonexistent-uuid'})

        # Execute & Verify
        assert await service.list_event_logs(WORKSPACE_UUID, 'nonexistent-uuid', 0, 10) == ([], 0)

    async def test_list_event_logs_returns_logs(self):
        """Returns logs from runtime bot logger."""
        # Setup
        ap = SimpleNamespace()
        ap.platform_mgr = SimpleNamespace()

        # Mock runtime bot with logger
        runtime_bot = SimpleNamespace()
        runtime_bot.logger = SimpleNamespace()
        runtime_bot.logger.get_logs = AsyncMock(
            return_value=([SimpleNamespace(to_json=Mock(return_value={'msg': 'log1'}))], 5)
        )
        ap.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=runtime_bot)

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value={'uuid': 'bot-uuid'})

        # Execute
        logs, total = await service.list_event_logs(WORKSPACE_UUID, 'bot-uuid', 0, 10)

        # Verify
        assert len(logs) == 1
        assert logs[0] == {'msg': 'log1'}
        assert total == 5


class TestBotServiceListEventRouteStatuses:
    """Tests for event route status when a persisted Bot is not running."""

    async def test_returns_saved_routes_when_runtime_bot_is_unavailable(self):
        ap = SimpleNamespace()
        ap.monitoring_service = SimpleNamespace(route_counts_24h=AsyncMock(return_value={}))
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=None)

        service = BotService(ap)
        service.get_bot = AsyncMock(
            return_value={
                'uuid': 'bot-uuid',
                'event_bindings': [
                    {
                        'id': 'binding-1',
                        'event_pattern': 'message.received',
                        'target_type': 'agent',
                        'target_uuid': 'agent-1',
                        'enabled': True,
                    }
                ],
            }
        )

        result = await service.list_event_route_statuses(WORKSPACE_UUID, 'bot-uuid')

        assert result['routes'] == [
            {
                'binding_id': 'binding-1',
                'counts_24h': {'ai': 0, 'command': 0, 'plugin': 0, 'policy': 0},
                'event_pattern': 'message.received',
                'event_type': None,
                'target_type': 'agent',
                'target_uuid': 'agent-1',
                'last_status': None,
                'failure_code': None,
                'reason': None,
                'run_id': None,
                'timestamp': None,
                'seq_id': None,
                'level': None,
                'message': '',
                'order': 0,
                'enabled': True,
                'current': True,
            }
        ]
        assert result['unmatched_events'] == []
        assert result['stale_routes'] == []


class TestBotServiceHttpBotInboundTest:
    async def test_sends_signed_message_through_public_ingress(self):
        ap = SimpleNamespace(
            instance_config=SimpleNamespace(data={'api': {'port': 5300}}),
        )
        service = BotService(ap)
        service.get_bot = AsyncMock(
            return_value={
                'uuid': 'http-bot-uuid',
                'adapter': 'http_bot',
                'adapter_config': {
                    'signature_required': True,
                    'inbound_secret': 'test-secret',
                },
                'enable': True,
            }
        )
        response = MagicMock(status=202)
        session = MagicMock()
        session.post.return_value.__aenter__ = AsyncMock(return_value=response)
        session.post.return_value.__aexit__ = AsyncMock(return_value=None)

        with (
            patch('langbot.pkg.api.http.service.bot.httpclient.get_session', return_value=session),
            patch(
                'langbot.pkg.api.http.service.bot.httpclient.read_json_limited',
                new=AsyncMock(
                    return_value={
                        'code': 0,
                        'data': {
                            'session_id': 'wizard-session',
                            'accepted_message_id': 'in-message',
                        },
                    }
                ),
            ),
        ):
            result = await service.send_http_bot_test_message(
                WORKSPACE_UUID,
                'http-bot-uuid',
                'hello',
            )

        assert result['accepted_message_id'] == 'in-message'
        request = session.post.call_args
        assert request.args[0] == 'http://127.0.0.1:5300/bots/http-bot-uuid'
        payload = json.loads(request.kwargs['data'])
        assert payload['message'] == [{'type': 'Plain', 'text': 'hello'}]
        headers = request.kwargs['headers']
        assert headers['X-LB-Timestamp']
        signing_input = headers['X-LB-Timestamp'].encode() + b'.' + request.kwargs['data']
        digest = hmac.new(b'test-secret', signing_input, hashlib.sha256).hexdigest()
        assert headers['X-LB-Signature'] == f'sha256={digest}'

    async def test_rejects_non_http_bot(self):
        service = BotService(SimpleNamespace())
        service.get_bot = AsyncMock(
            return_value={
                'uuid': 'telegram-bot',
                'adapter': 'telegram',
                'adapter_config': {},
                'enable': True,
            }
        )

        with pytest.raises(ValueError, match='only available for HTTP Bot'):
            await service.send_http_bot_test_message(
                WORKSPACE_UUID,
                'telegram-bot',
                'hello',
            )


class TestBotServiceSendMessage:
    """Tests for send_message method."""

    async def test_send_message_bot_not_found_raises(self):
        """Raises Exception when bot not found."""
        # Setup
        ap = SimpleNamespace()
        ap.platform_mgr = SimpleNamespace()
        ap.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=None)

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value={'uuid': 'nonexistent-uuid'})

        # Execute & Verify
        with pytest.raises(Exception, match='Bot not found'):
            await service.send_message(WORKSPACE_UUID, 'nonexistent-uuid', 'group', '123', {'test': 'data'})

    async def test_send_message_invalid_message_chain_raises(self):
        """Raises Exception when message_chain_data is invalid."""
        # Setup
        ap = SimpleNamespace()
        ap.platform_mgr = SimpleNamespace()

        runtime_bot = SimpleNamespace()
        runtime_bot.adapter = SimpleNamespace()
        runtime_bot.adapter.send_message = AsyncMock()
        ap.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=runtime_bot)

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value={'uuid': 'bot-uuid'})

        # Execute & Verify - invalid format should raise
        with pytest.raises(Exception, match='Invalid message_chain format'):
            await service.send_message(WORKSPACE_UUID, 'bot-uuid', 'group', '123', {'invalid': 'format'})

    @pytest.mark.parametrize(('target_type', 'target_id'), [('group', 123), ('person', 'user-456')])
    async def test_send_message_valid_call(self, target_type, target_id):
        """Sends message through adapter when all valid."""
        # Setup
        ap = SimpleNamespace()
        ap.platform_mgr = SimpleNamespace()

        runtime_bot = SimpleNamespace()
        runtime_bot.adapter = SimpleNamespace()
        runtime_bot.adapter.send_message = AsyncMock()
        ap.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=runtime_bot)

        service = BotService(ap)
        service.get_bot = AsyncMock(return_value={'uuid': 'bot-uuid'})

        from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

        expected_chain = MessageChain([Plain(text='Hello')])
        message_chain_data = expected_chain.model_dump()
        await service.send_message(WORKSPACE_UUID, 'bot-uuid', target_type, target_id, message_chain_data)

        service.get_bot.assert_awaited_once_with(WORKSPACE_UUID, 'bot-uuid', include_secret=False)
        ap.platform_mgr.get_bot_by_uuid.assert_awaited_once_with(WORKSPACE_UUID, 'bot-uuid')
        runtime_bot.adapter.send_message.assert_awaited_once()
        sent_target_type, sent_target_id, sent_chain = runtime_bot.adapter.send_message.await_args.args
        assert sent_target_type == target_type
        assert sent_target_id == str(target_id)
        assert isinstance(sent_chain, MessageChain)
        assert sent_chain.model_dump() == expected_chain.model_dump()
        assert str(sent_chain) == 'Hello'


class TestBotServiceTextFieldLength:
    """Over-long name/description are rejected before the VARCHAR(255) write."""

    @staticmethod
    def _service():
        ap = SimpleNamespace(
            persistence_mgr=SimpleNamespace(execute_async=AsyncMock()),
            instance_config=SimpleNamespace(data={'system': {'limitation': {'max_bots': -1}}}),
            platform_mgr=SimpleNamespace(load_bot=AsyncMock(), get_bot_by_uuid=AsyncMock(return_value=None)),
            pipeline_service=SimpleNamespace(get_pipelines=AsyncMock(return_value=[{'uuid': 'default-pipeline'}])),
        )
        return ap, BotService(ap)

    @pytest.mark.parametrize('field', ['name', 'description'])
    async def test_create_rejects_over_long_text_without_writing(self, field):
        ap, service = self._service()
        bot_data = {'name': 'Bot', 'description': '', 'adapter': 'telegram', 'adapter_config': {}}
        bot_data[field] = '机' * 256

        with pytest.raises(ValueError, match=f'bot_data.{field} must be at most 255 characters'):
            await service.create_bot(WORKSPACE_UUID, bot_data)

        assert all(not call.args[0].is_insert for call in ap.persistence_mgr.execute_async.await_args_list)
        ap.platform_mgr.load_bot.assert_not_awaited()

    @pytest.mark.parametrize('field', ['name', 'description'])
    async def test_update_rejects_over_long_text_without_writing(self, field):
        ap, service = self._service()

        with pytest.raises(ValueError, match=f'bot_data.{field} must be at most 255 characters'):
            await service.update_bot(WORKSPACE_UUID, 'bot-uuid', {field: 'x' * 256})

        ap.persistence_mgr.execute_async.assert_not_awaited()

    async def test_text_at_the_limit_is_accepted(self):
        _, service = self._service()
        data = await service._prepare_bot_data(
            WORKSPACE_UUID, {'name': '机' * 255, 'description': 'x' * 255}, include_uuid=False
        )
        assert len(data['name']) == 255 and len(data['description']) == 255
