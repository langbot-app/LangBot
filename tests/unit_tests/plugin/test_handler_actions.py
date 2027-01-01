"""Unit tests for RuntimeConnectionHandler action handlers."""

from __future__ import annotations

import base64
import logging
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.provider import message as provider_message
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction, RuntimeToLangBotAction
from langbot_plugin.entities.io.context import ActionContext, InstallationBinding

from langbot.pkg.box.binding import run_context
from tests.utils.box import bind_run, make_binding
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence.bstorage import BinaryStorage
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.storage.mgr import StorageMgr

from langbot.pkg.provider.tools.errors import ToolExecutionDeniedError

from tests.utils.plugin_installations import install_legacy_plugin

pytestmark = pytest.mark.usefixtures('installed_legacy_plugin')


TEST_EXECUTION_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)


def canonical_binary_key(owner_type: str, owner: str, key: str) -> str:
    return StorageMgr.canonical_binary_storage_key(
        TEST_EXECUTION_CONTEXT,
        owner_type=owner_type,
        owner=owner,
        key=key,
    )


def make_handler(app, workspace_context: ActionContext | None = None):
    """Create a RuntimeConnectionHandler with mocked external connection."""
    from langbot.pkg.plugin.handler import RuntimeConnectionHandler

    workspace_context = workspace_context or ActionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
    )
    app.workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(
            return_value=SimpleNamespace(
                instance_uuid=workspace_context.instance_uuid,
                workspace_uuid=workspace_context.workspace_uuid,
                placement_generation=workspace_context.placement_generation,
            )
        )
    )
    runtime_handler = RuntimeConnectionHandler(
        Mock(),
        AsyncMock(return_value=True),
        app,
    )
    plugin_identity = getattr(app, '__dict__', {}).get(
        '_test_plugin_identity',
        'test-author/test-plugin',
    )
    plugin_author, plugin_name = plugin_identity.split('/', 1)
    installation_binding = InstallationBinding(
        **workspace_context.model_dump(exclude_none=True),
        installation_uuid='00000000-0000-4000-8000-000000000001',
        runtime_revision=1,
        artifact_digest='a' * 64,
    )
    runtime_handler.register_installation_binding(
        installation_binding,
        plugin_author=plugin_author,
        plugin_name=plugin_name,
    )
    runtime_handler._current_action_context.set(installation_binding)
    install_legacy_plugin(app, installation_binding, plugin_author, plugin_name)
    if getattr(app, 'plugin_connector', None) is None:
        app.plugin_connector = SimpleNamespace()
    app.plugin_connector._runtime_handler = lambda: runtime_handler
    query_pool = getattr(app, 'query_pool', None)
    if query_pool is not None and isinstance(
        getattr(query_pool, 'cached_queries', None),
        dict,
    ):

        def scoped_query(query):
            if query is not None:
                query.instance_uuid = workspace_context.instance_uuid
                query.workspace_uuid = workspace_context.workspace_uuid
                query.placement_generation = workspace_context.placement_generation
            return query

        normalized_queries = {}
        legacy_query_index = {}
        for cache_key, query in list(query_pool.cached_queries.items()):
            if isinstance(cache_key, int):
                query_uuid = f'test-query-{cache_key}'
                setattr(query, 'query_uuid', query_uuid)
                normalized_queries[(workspace_context.workspace_uuid, query_uuid)] = query
                legacy_query_index[(workspace_context.workspace_uuid, cache_key)] = query_uuid
            elif isinstance(cache_key, str):
                setattr(query, 'query_uuid', cache_key)
                normalized_queries[(workspace_context.workspace_uuid, cache_key)] = query
            else:
                normalized_queries[cache_key] = query
        query_pool.cached_queries = normalized_queries
        query_pool.legacy_query_index = legacy_query_index

        query_pool.get_query = AsyncMock(
            side_effect=lambda workspace_uuid, query_uuid: scoped_query(query_pool.cached_queries.get(query_uuid))
        )
        query_pool.get_query_by_legacy_id = AsyncMock(
            side_effect=lambda workspace_uuid, query_id: scoped_query(query_pool.cached_queries.get(query_id))
        )
    return runtime_handler


def make_result(first_item=None):
    result = Mock()
    result.first = Mock(return_value=first_item)
    return result


def make_agent_resources(
    models: list[dict] | None = None,
    tools: list[dict] | None = None,
    knowledge_bases: list[dict] | None = None,
):
    """Create a minimal AgentRun resources payload for run-scoped action tests."""
    return {
        'models': models or [],
        'tools': tools or [],
        'knowledge_bases': knowledge_bases or [],
        'files': [],
        'storage': {'plugin_storage': False, 'workspace_storage': False},
        'platform_capabilities': {},
    }


class TestRagRerankAction:
    """Tests for RAG rerank action handler."""

    @pytest.fixture
    def app(self):
        mock_app = Mock()
        mock_app.model_mgr = Mock()
        mock_app.persistence_mgr = Mock()
        mock_app.persistence_mgr.execute_async = AsyncMock(return_value=make_result(SimpleNamespace(uuid='rerank-1')))
        mock_app.logger = Mock()
        return mock_app

    @pytest.mark.asyncio
    async def test_invokes_rerank_model_and_sorts_scores(self, app):
        """Rerank action uses the selected model and returns top scores."""
        provider = Mock()
        provider.invoke_rerank = AsyncMock(
            return_value=[
                {'index': 0, 'relevance_score': 0.2},
                {'index': 1, 'relevance_score': 0.9},
            ]
        )
        rerank_model = SimpleNamespace(provider=provider)
        app.model_mgr.get_rerank_model_by_uuid = AsyncMock(return_value=rerank_model)
        runtime_handler = make_handler(app)

        response = await runtime_handler.actions[PluginToRuntimeAction.INVOKE_RERANK.value](
            {
                'rerank_model_uuid': 'rerank-1',
                'query': 'hello',
                'documents': ['a', 'b'],
                'top_k': 1,
                'extra_args': {'return_documents': False},
            }
        )

        assert response.code == 0
        assert response.data['results'] == [{'index': 1, 'relevance_score': 0.9}]
        app.model_mgr.get_rerank_model_by_uuid.assert_awaited_once_with(
            TEST_EXECUTION_CONTEXT,
            'rerank-1',
        )
        provider.invoke_rerank.assert_awaited_once_with(
            model=rerank_model,
            query='hello',
            documents=['a', 'b'],
            extra_args={'return_documents': False},
            execution_context=TEST_EXECUTION_CONTEXT,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize('top_k', [2, None])
    async def test_rerank_counts_distinct_submitted_documents_before_top_k(self, app, top_k):
        documents = [f'passage {i}' for i in range(65)]
        provider = SimpleNamespace(
            invoke_rerank=AsyncMock(
                return_value=[
                    {'index': 64, 'relevance_score': 1.0},  # Outside the submitted batch.
                    {'index': -1, 'relevance_score': 1.0},
                    {'index': True, 'relevance_score': 1.0},
                    {'index': 1, 'relevance_score': 0.2},
                    {'index': 63, 'relevance_score': 0.9},
                    {'index': 63, 'relevance_score': 0.8},
                    {'index': 0, 'relevance_score': 0.7},
                    {'index': 1, 'relevance_score': 0.7},
                ]
            )
        )
        app.model_mgr.get_rerank_model_by_uuid = AsyncMock(return_value=SimpleNamespace(provider=provider))
        response = await make_handler(app).actions[PluginToRuntimeAction.INVOKE_RERANK.value](
            {'rerank_model_uuid': 'rerank-1', 'query': 'hello', 'documents': documents, 'top_k': top_k}
        )

        assert response.code == 0
        provider.invoke_rerank.assert_awaited_once()
        assert provider.invoke_rerank.await_args.kwargs['documents'] == documents[:64]
        expected = [
            {'index': 63, 'relevance_score': 0.9},
            {'index': 0, 'relevance_score': 0.7},
            {'index': 1, 'relevance_score': 0.7},
        ]
        assert response.data['results'] == expected[:top_k]

    @pytest.mark.asyncio
    async def test_returns_error_when_rerank_model_missing(self, app):
        """Missing rerank model returns an action error."""
        app.model_mgr.get_rerank_model_by_uuid = AsyncMock(side_effect=ValueError('not found'))
        runtime_handler = make_handler(app)

        response = await runtime_handler.actions[PluginToRuntimeAction.INVOKE_RERANK.value](
            {
                'rerank_model_uuid': 'missing',
                'query': 'hello',
                'documents': ['a'],
            }
        )

        assert response.code != 0
        assert 'Rerank model with rerank_model_uuid missing not found' in response.message


class TestInitializePluginSettings:
    """Tests for initialize_plugin_settings action handler."""

    @pytest.fixture
    def app(self):
        mock_app = Mock()
        mock_app.persistence_mgr = Mock()
        mock_app.persistence_mgr.execute_async = AsyncMock()
        mock_app.logger = Mock()
        return mock_app

    @pytest.mark.asyncio
    async def test_rejects_desired_installation_when_setting_not_exists(self, app):
        """A desired-state worker cannot create an unowned Core setting row."""
        runtime_handler = make_handler(app)
        app.persistence_mgr.execute_async.return_value = make_result()

        response = await runtime_handler.actions[RuntimeToLangBotAction.INITIALIZE_PLUGIN_SETTINGS.value](
            {
                'plugin_author': 'test-author',
                'plugin_name': 'test-plugin',
                'install_source': 'local',
                'install_info': {'path': '/test'},
            }
        )

        assert response.code != 0
        assert 'Plugin installation setting was not found' in response.message
        app.persistence_mgr.execute_async.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_existing_desired_setting_remains_core_owned(self, app, plugin_db):
        """Runtime initialization validates identity without rewriting Core state."""
        import sqlalchemy
        from langbot.pkg.entity.persistence.plugin import PluginSetting

        runtime_handler = make_handler(app)
        existing_setting = PluginSetting(
            workspace_uuid='workspace-a',
            plugin_author='test-author',
            plugin_name='test-plugin',
            enabled=False,
            priority=5,
            config={'key': 'value'},
            installation_uuid='00000000-0000-4000-8000-000000000001',
            runtime_revision=1,
            artifact_digest='a' * 64,
        )
        other_setting = PluginSetting(
            workspace_uuid='workspace-b',
            plugin_author='test-author',
            plugin_name='test-plugin',
            enabled=True,
        )
        plugin_db.add_all([other_setting, existing_setting])
        await plugin_db.flush()

        async def execute(statement):
            result = await plugin_db.execute(statement)
            return result.scalars() if statement.is_select or statement.is_update else result

        app.persistence_mgr.execute_async.side_effect = execute
        before = (
            (
                await plugin_db.execute(
                    sqlalchemy.select(*PluginSetting.__table__.c).order_by(PluginSetting.workspace_uuid)
                )
            )
            .mappings()
            .all()
        )

        response = await runtime_handler.actions[RuntimeToLangBotAction.INITIALIZE_PLUGIN_SETTINGS.value](
            {
                'plugin_author': 'test-author',
                'plugin_name': 'test-plugin',
                'install_source': 'github',
                'install_info': {'repo': 'author/name'},
            }
        )

        assert response.code == 0
        app.persistence_mgr.execute_async.assert_awaited_once()
        plugin_db.expire_all()
        after = (
            (
                await plugin_db.execute(
                    sqlalchemy.select(*PluginSetting.__table__.c).order_by(PluginSetting.workspace_uuid)
                )
            )
            .mappings()
            .all()
        )
        assert after == before

    @pytest.mark.asyncio
    async def test_logs_leveled_exception_when_persistence_fails(self, app, capsys):
        """INITIALIZE_PLUGIN_SETTINGS logs a leveled traceback and preserves ActionResponse.error."""
        import io
        import logging
        from langbot_plugin.utils.log import ServiceFormatter
        from tools.base.service_logs import records as parse_service_logs

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(ServiceFormatter('CORE'))
        logger = logging.Logger('test-init-plugin-settings', level=logging.INFO)
        logger.addHandler(handler)
        app.logger = logger

        runtime_handler = make_handler(app)
        app.persistence_mgr.execute_async.side_effect = RuntimeError('db write failed')

        response = await runtime_handler.actions[RuntimeToLangBotAction.INITIALIZE_PLUGIN_SETTINGS.value](
            {
                'plugin_author': 'test-author',
                'plugin_name': 'test-plugin',
                'install_source': 'local',
                'install_info': {'path': '/test'},
            }
        )

        assert response.code != 0
        assert response.message == 'Failed to initialize plugin settings: db write failed'
        assert capsys.readouterr().err == ''
        parsed = [rec for rec in parse_service_logs(stream.getvalue().splitlines(), 'core') if rec.level == 'ERROR']
        assert len(parsed) == 1
        assert 'Failed to initialize plugin settings for test-author/test-plugin' in parsed[0].msg
        assert 'RuntimeError: db write failed' in parsed[0].msg
        assert any('Traceback (most recent call last):' in line for line in parsed[0].continuation)


class TestBinaryStorage:
    """Drive the registered actions and inspect committed state from outside their unit of work."""

    pytestmark = pytest.mark.asyncio
    owner = 'test-author/test-plugin'
    legacy_key = 'plugin:test-author/test-plugin:document'
    canonical_key = canonical_binary_key('plugin', owner, 'document')

    @pytest.fixture
    async def storage(self, plugin_db):
        await plugin_db.commit()
        config = {'max_value_bytes': 1024}
        app = SimpleNamespace(instance_config=SimpleNamespace(data={'plugin': {'binary_storage': config}}))
        app.persistence_mgr = PersistenceManager(app, mode=PersistenceMode.CLOUD_RUNTIME)
        app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: plugin_db.bind)
        handler = make_handler(app)

        async def call(action, *, key='document', value=None, owner_type='plugin'):
            # Pre-0.7.20 clients also pass a display owner. The installation determines ownership.
            payload = {'owner_type': owner_type, 'owner': 'client-supplied'}
            if action != 'get_binary_storage_keys':
                payload['key'] = key
            if value is not None:
                payload['value_base64'] = base64.b64encode(value).decode()
            return await handler.actions[action](payload)

        async def rows():
            async with plugin_db.bind.connect() as conn:
                return (await conn.execute(sa.select(BinaryStorage))).all()

        async def seed(*entries):
            async with plugin_db.bind.begin() as conn:
                await conn.execute(
                    sa.insert(BinaryStorage),
                    [
                        dict(
                            workspace_uuid=workspace,
                            unique_key=unique,
                            key=key,
                            owner_type='plugin',
                            owner=owner,
                            value=b'original',
                        )
                        for workspace, unique, key, owner in entries
                    ],
                )

        return SimpleNamespace(app=app, call=call, config=config, rows=rows, seed=seed, engine=plugin_db.bind)

    async def test_round_trip_and_overwrite_keep_a_single_row(self, storage):
        for value in (bytes(range(256)) * 4, b'edited', b''):
            written = await storage.call('set_binary_storage', value=value)
            assert written.code == 0, written.message
            read = await storage.call('get_binary_storage')
            assert read.code == 0 and base64.b64decode(read.data['value_base64']) == value
            (row,) = await storage.rows()
            assert (row.workspace_uuid, row.owner_type, row.owner, row.key) == (
                'workspace-a',
                'plugin',
                self.owner,
                'document',
            )
            assert row.unique_key == self.canonical_key and row.value == value

    @pytest.mark.parametrize('limit', [0, 1024, 'invalid', -1])
    async def test_limits_apply_to_decoded_bytes_and_failed_writes_preserve_data(self, storage, limit, monkeypatch):
        from langbot.pkg.api.application import capabilities

        await storage.seed(('workspace-a', self.canonical_key, 'document', self.owner))
        storage.config['max_value_bytes'] = limit
        monkeypatch.setattr(capabilities, 'DEFAULT_STORAGE_VALUE_BYTES', 1024)
        size = 1024 if limit != 0 else 0
        for count in (size + 1, size + 128):
            result = await storage.call('set_binary_storage', value=b'x' * count)
            assert result.code != 0 and 'limit' in result.message
            (row,) = await storage.rows()
            assert row.value == b'original'
        if limit == 0:
            assert (await storage.call('get_binary_storage')).code != 0
        assert (await storage.call('set_binary_storage', value=b'x' * size)).code == 0

    async def test_workspace_storage_is_shared_with_workflows_but_plugin_state_is_private(self, storage):
        from langbot.pkg.api.application import workflow_operations
        from langbot.pkg.workflow.runtime import WorkflowRuntime

        workflow = WorkflowRuntime(TEST_EXECUTION_CONTEXT, workflow_uuid='flow', run_id='run')
        workflow_operations.bind(storage.app, workflow)
        assert (await storage.call('set_binary_storage', value=b'private')).code == 0
        args = {'key': 'document'}
        assert not (await workflow.api('get_binary_storage', args, {}))['found']
        await workflow.api('set_binary_storage', {**args, 'value': '共享'}, {})
        shared = await storage.call('get_binary_storage', owner_type='workspace')
        assert shared.code == 0 and base64.b64decode(shared.data['value_base64']).decode() == '共享'
        assert (await storage.call('set_binary_storage', owner_type='workspace', value=b'new')).code == 0
        assert (await workflow.api('get_binary_storage', args, {}))['value'] == 'new'
        await workflow.api('delete_binary_storage', args, {})
        private = await storage.call('get_binary_storage')
        assert private.code == 0 and base64.b64decode(private.data['value_base64']) == b'private'

    async def test_list_and_delete_cover_both_formats_and_preserve_other_owners(self, storage):
        await storage.seed(
            ('workspace-a', self.legacy_key, 'document', self.owner),
            ('workspace-a', self.canonical_key, 'document', self.owner),
            ('workspace-a', 'plugin:other/plugin:peer', 'peer', 'other/plugin'),
            ('workspace-b', 'plugin:test-author/test-plugin:other', 'other', self.owner),
            ('workspace-b', self.legacy_key, 'document', self.owner),
        )
        listed = await storage.call('get_binary_storage_keys')
        assert listed.code == 0 and listed.data == {'keys': ['document']}
        assert (await storage.call('delete_binary_storage')).code == 0
        missing = await storage.call('get_binary_storage')
        assert missing.code != 0 and 'not found' in missing.message
        assert sorted((row.workspace_uuid, row.key) for row in await storage.rows()) == [
            ('workspace-a', 'peer'),
            ('workspace-b', 'document'),
            ('workspace-b', 'other'),
        ]

    async def test_read_leaves_legacy_data_intact_and_write_adopts_it(self, storage):
        await storage.seed(('workspace-a', self.legacy_key, 'document', self.owner))
        response = await storage.call('get_binary_storage')
        assert response.code == 0 and base64.b64decode(response.data['value_base64']) == b'original'
        (old,) = await storage.rows()
        assert old.unique_key == self.legacy_key
        assert (await storage.call('set_binary_storage', value=b'changed')).code == 0
        (new,) = await storage.rows()
        assert new.unique_key == self.canonical_key and new.value == b'changed'

    @pytest.mark.parametrize('operation', ['read_during_move', 'write_during_move', 'write_during_delete'])
    async def test_legacy_change_during_access_does_not_lose_data(self, storage, operation):
        await storage.seed(('workspace-a', self.legacy_key, 'document', self.owner))
        reading = operation == 'read_during_move'
        changed = False

        # Apply a competing change in SQLite after the read snapshot or just before
        # the write. Exercise actual row counts without prescribing a SQL string.
        def intervene(conn, statement, *args):
            nonlocal changed
            if changed or not (statement.is_select if reading else statement.is_dml):
                return
            changed = True
            if operation == 'write_during_delete':
                conn.execute(sa.delete(BinaryStorage))
            else:
                conn.execute(sa.update(BinaryStorage).values(unique_key=self.canonical_key))

        event = 'after_execute' if reading else 'before_execute'
        sa.event.listen(storage.engine.sync_engine, event, intervene)
        try:
            if reading:
                result = await storage.call('get_binary_storage')
                assert result.code == 0 and base64.b64decode(result.data['value_base64']) == b'original'
            else:
                result = await storage.call('set_binary_storage', value=b'latest')
                assert result.code == 0, result.message
        finally:
            sa.event.remove(storage.engine.sync_engine, event, intervene)
        assert changed
        expected = b'original' if reading else b'latest'
        assert [(row.unique_key, row.value) for row in await storage.rows()] == [(self.canonical_key, expected)]


class TestGetPluginSettings:
    """Tests for get_plugin_settings action handler with defaults."""

    @pytest.fixture
    def app(self):
        mock_app = Mock()
        mock_app.persistence_mgr = Mock()
        mock_app.persistence_mgr.execute_async = AsyncMock()
        return mock_app

    @pytest.mark.asyncio
    async def test_rejects_desired_installation_when_setting_not_found(self, app):
        """A desired-state worker cannot synthesize settings for a missing row."""
        runtime_handler = make_handler(app)
        app.persistence_mgr.execute_async.return_value = make_result()

        with pytest.raises(ValueError, match='Plugin installation setting was not found'):
            await runtime_handler.actions[RuntimeToLangBotAction.GET_PLUGIN_SETTINGS.value](
                {
                    'plugin_author': 'test-author',
                    'plugin_name': 'test-plugin',
                }
            )

    @pytest.mark.asyncio
    async def test_returns_actual_values_when_setting_exists(self, app):
        """Persisted plugin setting values override defaults."""
        runtime_handler = make_handler(app)
        setting = SimpleNamespace(
            enabled=False,
            priority=10,
            config={'custom': 'config'},
            install_source='github',
            install_info={'repo': 'test/repo'},
            installation_uuid='00000000-0000-4000-8000-000000000001',
            runtime_revision=1,
            artifact_digest='a' * 64,
        )
        app.persistence_mgr.execute_async.return_value = make_result(setting)

        response = await runtime_handler.actions[RuntimeToLangBotAction.GET_PLUGIN_SETTINGS.value](
            {
                'plugin_author': 'test-author',
                'plugin_name': 'test-plugin',
            }
        )

        assert response.code == 0
        assert response.data == {
            'enabled': False,
            'priority': 10,
            'plugin_config': {'custom': 'config'},
            'install_source': 'github',
            'install_info': {'repo': 'test/repo'},
            'installation_uuid': '00000000-0000-4000-8000-000000000001',
            'runtime_revision': 1,
            'artifact_digest': 'a' * 64,
        }

    @pytest.mark.asyncio
    async def test_coerces_string_scalars_from_stored_manifest_without_rewriting_the_row(self, app):
        """Load-time coercion fixes plugin reads before the next save."""

        runtime_handler = make_handler(app)
        setting = SimpleNamespace(
            enabled=True,
            priority=0,
            config={
                'max_messages': '500',
                'auto_summary_enabled': 'false',
                'language': 'zh_Hans',
            },
            install_source='local',
            install_info={
                '_manifest': {
                    'spec': {
                        'config': [
                            {'name': 'max_messages', 'type': 'int'},
                            {'name': 'auto_summary_enabled', 'type': 'bool'},
                            {'name': 'language', 'type': 'select'},
                        ]
                    }
                }
            },
            installation_uuid='00000000-0000-4000-8000-000000000001',
            runtime_revision=1,
            artifact_digest='a' * 64,
        )
        app.persistence_mgr.execute_async.return_value = make_result(setting)

        response = await runtime_handler.actions[RuntimeToLangBotAction.GET_PLUGIN_SETTINGS.value](
            {
                'plugin_author': 'test-author',
                'plugin_name': 'test-plugin',
            }
        )

        assert response.code == 0
        plugin_config = response.data['plugin_config']
        assert plugin_config['max_messages'] == 500
        assert plugin_config['auto_summary_enabled'] is False
        assert plugin_config['language'] == 'zh_Hans'
        assert 600 > plugin_config['max_messages']
        assert setting.config['max_messages'] == '500'
        assert setting.config['auto_summary_enabled'] == 'false'


class TestGetConfigFile:
    """Plugin config files remain bound to the trusted runtime placement."""

    WORKSPACE_A = '11111111-1111-4111-8111-111111111111'
    WORKSPACE_B = '22222222-2222-4222-8222-222222222222'

    @pytest.fixture
    def app(self):
        mock_app = Mock()
        mock_app.persistence_mgr = Mock()
        mock_app.persistence_mgr.execute_async = AsyncMock()
        mock_app.storage_mgr = StorageMgr(mock_app)
        mock_app.storage_mgr.storage_provider = SimpleNamespace(
            load_bounded=AsyncMock(return_value=b'plugin config bytes')
        )
        mock_app.logger = Mock()
        return mock_app

    @staticmethod
    def object_key(
        *,
        workspace_uuid: str = WORKSPACE_A,
        placement_generation: int = 1,
        owner_type: str = 'plugin_config',
    ) -> str:
        return StorageMgr.scoped_object_key(
            ExecutionContext(
                instance_uuid='instance-a',
                workspace_uuid=workspace_uuid,
                placement_generation=placement_generation,
            ),
            owner_type=owner_type,
            owner=workspace_uuid,
            key='config.json',
        )

    async def invoke(self, app, file_key: str):
        runtime_handler = make_handler(
            app,
            ActionContext(
                instance_uuid='instance-a',
                workspace_uuid=self.WORKSPACE_A,
                placement_generation=1,
            ),
        )
        app.persistence_mgr.execute_async.return_value = make_result(
            SimpleNamespace(config={'uploaded_file': file_key})
        )
        return await runtime_handler.actions[PluginToRuntimeAction.GET_CONFIG_FILE.value]({'file_key': file_key})

    @pytest.mark.asyncio
    async def test_loads_config_file_from_same_workspace_generation(self, app):
        file_key = self.object_key()

        response = await self.invoke(app, file_key)

        assert response.code == 0
        assert base64.b64decode(response.data['file_base64']) == b'plugin config bytes'
        app.storage_mgr.storage_provider.load_bounded.assert_awaited_once_with(
            file_key,
            max_bytes=10 * 1024 * 1024,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'file_key',
        [
            object_key.__func__(workspace_uuid=WORKSPACE_B),
            object_key.__func__(placement_generation=2),
            object_key.__func__(owner_type='upload_document'),
        ],
        ids=['other-workspace', 'stale-generation', 'wrong-owner-type'],
    )
    async def test_rejects_config_file_outside_trusted_scope(self, app, file_key):
        response = await self.invoke(app, file_key)

        assert response.code != 0
        assert 'Failed to load config file' in response.message
        app.storage_mgr.storage_provider.load_bounded.assert_not_awaited()


class TestHandlerQueryLookup:
    """Tests for query lookup in cached_queries."""

    @pytest.fixture
    def app(self):
        mock_app = Mock()
        mock_app.query_pool = Mock()
        mock_app.query_pool.cached_queries = {}
        mock_app.logger = Mock()
        return mock_app

    @pytest.mark.asyncio
    async def test_query_not_found_returns_error(self, app):
        """Query-bound actions return error when query_id is not cached."""
        runtime_handler = make_handler(app)

        response = await runtime_handler.actions[PluginToRuntimeAction.GET_BOT_UUID.value](
            {
                'query_id': 'nonexistent-query',
            }
        )

        assert response.code != 0
        assert 'nonexistent-query' in response.message

    @pytest.mark.asyncio
    async def test_query_found_returns_success(self, app):
        """Query-bound actions read data from the cached query object."""
        runtime_handler = make_handler(app)
        query = SimpleNamespace(variables={}, bot_uuid='test-bot-uuid')
        app.query_pool.cached_queries['existing-query'] = query

        response = await runtime_handler.actions[PluginToRuntimeAction.GET_BOT_UUID.value](
            {
                'query_id': 'existing-query',
            }
        )

        assert response.code == 0
        assert response.data == {'bot_uuid': 'test-bot-uuid'}


class TestAgentRunProxyActions:
    """Tests for Runner proxy actions that need host Query semantics."""

    @pytest.fixture
    def app(self):
        mock_app = Mock()
        mock_app.logger = Mock()
        mock_app.query_pool = Mock()
        mock_app.query_pool.cached_queries = {}
        mock_app.model_mgr = Mock()
        mock_app.model_mgr.get_model_by_uuid = AsyncMock()
        mock_app.model_mgr.get_rerank_model_by_uuid = AsyncMock()
        mock_app.tool_mgr = Mock()
        mock_app.tool_mgr.execute_func_call = AsyncMock(return_value={'ok': True})
        mock_app.tool_mgr.get_resolved_tool_catalog = AsyncMock(
            return_value=[
                {'name': 'test/search', 'source': 'mcp', 'source_id': 'bound-mcp'},
                {'name': 'langbot_mcp_read_resource', 'source': 'mcp', 'source_id': None},
                {'name': 'exec', 'source': 'builtin', 'source_id': None},
                {'name': 'read', 'source': 'builtin', 'source_id': None},
            ]
        )
        mock_app.tool_mgr.get_tool_detail = AsyncMock(
            return_value={
                'name': 'test/search',
                'description': 'Search test data',
                'human_desc': 'Search',
                'parameters': {'type': 'object'},
            }
        )
        mock_app.persistence_mgr = Mock()
        mock_app.persistence_mgr.execute_async = AsyncMock(
            return_value=make_result(SimpleNamespace(uuid='resource-test'))
        )
        mock_app._test_plugin_identity = 'test/runner'
        return mock_app

    @staticmethod
    def query(remove_think=True):
        return SimpleNamespace(
            pipeline_config={
                'ai': {
                    'runner': {'id': 'plugin:test/runner/default'},
                    'runner_config': {'plugin:test/runner/default': {'remove-think': remove_think}},
                }
            },
            variables={},
            prompt=SimpleNamespace(messages=[provider_message.Message(role='system', content='effective prompt')]),
        )

    @pytest.mark.asyncio
    async def test_get_prompt_returns_query_effective_prompt(self, app):
        """GET_PROMPT returns the preprocessed Query prompt for the active run."""
        from langbot.pkg.agent.runner.session_registry import get_session_registry

        run_id = 'run_proxy_get_prompt'
        query = self.query()
        query.variables['_host_prompt_preprocessing_system_context'] = [
            {'role': 'system', 'content': 'Retrieved historical evidence'},
        ]
        app.query_pool.cached_queries[900] = query

        registry = get_session_registry()
        await registry.unregister(run_id)
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=900,
            plugin_identity='test/runner',
            resources=make_agent_resources(),
            available_apis={'prompt_get': True},
        )

        runtime_handler = make_handler(app)

        try:
            response = await runtime_handler.actions[PluginToRuntimeAction.GET_PROMPT.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                }
            )
        finally:
            await registry.unregister(run_id)

        assert response.code == 0
        assert response.data['prompt'][0]['role'] == 'system'
        assert response.data['prompt'][0]['content'] == 'effective prompt'
        assert response.data['prompt'][1] == {'role': 'system', 'content': 'Retrieved historical evidence'}

    @pytest.fixture
    async def model_run(self):
        """Route SDK actions through an active Runner with separate model grants."""
        from langbot.pkg.agent.runner.session_registry import get_session_registry

        query = self.query()
        model = SimpleNamespace(
            model_entity=SimpleNamespace(workspace_uuid='workspace-a', abilities=[], extra_args={}),
            provider=SimpleNamespace(requester=SimpleNamespace()),
        )
        lookups = []

        async def resolve(context, model_uuid):
            lookups.append((context.workspace_uuid, model_uuid))
            return model

        app = SimpleNamespace(
            logger=logging.getLogger(__name__),
            _test_plugin_identity='test/runner',
            query_pool=SimpleNamespace(cached_queries={901: query}),
            model_mgr=SimpleNamespace(get_model_by_uuid=resolve),
        )
        actions = make_handler(app).actions
        registry = get_session_registry()
        run_id = 'test_proxy_models'
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=901,
            plugin_identity='test/runner',
            resources=make_agent_resources(
                models=[
                    {'model_id': 'chat', 'operations': ['invoke', 'stream']},
                    {'model_id': 'tokenizer', 'operations': ['count_tokens']},
                ]
            ),
        )
        try:
            yield SimpleNamespace(
                query=query,
                model=model,
                lookups=lookups,
                actions=actions,
                count=actions[PluginToRuntimeAction.COUNT_TOKENS.value],
                request={
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'llm_model_uuid': 'tokenizer',
                    'messages': [{'role': 'user', 'content': 'hello'}],
                },
            )
        finally:
            await registry.unregister(run_id)

    @staticmethod
    def search_tool():
        return {'name': 'search', 'human_desc': 'Search', 'description': 'Search', 'parameters': {'type': 'object'}}

    @pytest.mark.asyncio
    @pytest.mark.parametrize('streaming', [False, True], ids=['unary', 'stream'])
    async def test_invoke_llm_runner_context_and_usage(self, model_run, streaming):
        """Check the host/provider boundary and what the Runner actually receives."""
        from langbot.pkg.provider.modelmgr import requester as model_requester

        usage = {
            'prompt_tokens': 11,
            'completion_tokens': 7,
            'total_tokens': 18,
            'prompt_tokens_details': {'cached_tokens': 3},
        }
        usage_key = model_requester.LLM_USAGE_QUERY_VARIABLE
        requests = []

        class Provider:
            async def invoke_llm(self, **request):
                requests.append(request)
                request['query'].variables[usage_key] = usage
                return provider_message.Message(role='assistant', content='ok')

            async def invoke_llm_stream(self, **request):
                requests.append(request)
                yield provider_message.MessageChunk(role='assistant', content='ok')
                yield None  # Provider heartbeat.
                yield provider_message.MessageChunk(role='assistant', content=' done', is_final=True)
                request['query'].variables[usage_key] = usage

        model = model_run.model
        model.provider = Provider()
        model.model_entity.extra_args = {'temperature': 0.2, 'top_p': 0.8}
        payload = dict(
            model_run.request,
            llm_model_uuid='chat',
            funcs=[self.search_tool()],
            extra_args={'temperature': 0.7, 'presence_penalty': 0.1},
        )
        if streaming:
            payload['remove_think'] = False  # Explicit caller setting wins over pipeline defaults.
            stream = model_run.actions[PluginToRuntimeAction.INVOKE_LLM_STREAM.value](payload)
            responses = [item async for item in stream]
            assert [item.code for item in responses] == [0, 0, 0]
            assert [item.data['chunk']['content'] for item in responses[:-1]] == ['ok', ' done']
            assert responses[1].data['chunk']['is_final'] is True
            assert responses[-1].data == {'usage': usage}
        else:
            model.model_entity.abilities = ['func_call']
            result = await model_run.actions[PluginToRuntimeAction.INVOKE_LLM.value](payload)
            assert result.code == 0
            assert result.data['message']['content'] == 'ok'
            assert result.data['usage'] == usage

        (request,) = requests  # A duplicate generation would bill the user twice.
        assert request['query'] is model_run.query
        assert [(m.role, m.content) for m in request['messages']] == [('user', 'hello')]
        assert request['extra_args'] == {'temperature': 0.7, 'top_p': 0.8, 'presence_penalty': 0.1}
        assert request['remove_think'] is (not streaming)
        assert [tool.name for tool in request['funcs']] == ([] if streaming else ['search'])
        assert usage_key not in model_run.query.variables

    @pytest.mark.asyncio
    @pytest.mark.parametrize('code', ['content_policy', 'bad_request'])
    async def test_invoke_llm_stream_reports_content_policy_as_structured_error(self, model_run, code):
        from langbot.pkg.provider.modelmgr.errors import RequesterError

        async def refuse(**kwargs):
            raise RequesterError('blocked', code=code, status_code=400)
            yield  # pragma: no cover

        model_run.model.provider.invoke_llm_stream = refuse
        stream = model_run.actions[PluginToRuntimeAction.INVOKE_LLM_STREAM.value](
            dict(model_run.request, llm_model_uuid='chat')
        )
        if code == 'bad_request':
            with pytest.raises(RequesterError, match='blocked'):
                await anext(stream)
            return

        (result,) = [item async for item in stream]
        assert result.code != 0 and 'blocked' in result.message
        assert result.data['error']['code'] == 'content_policy'
        assert result.data['error']['retryable'] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'reasoning_level, suffix, expected',
        [
            (None, None, {'tokens': 37}),
            ('minimal', None, {'tokens': 37}),
            ('minimal', {'start': 1, 'max_tokens': 5}, {'suffix_tokens': 5, 'tokens': 37}),
            ('minimal', {'start': 1, 'max_tokens': 4}, {'suffix_tokens': 5, 'tokens': None}),
            (None, {'start': 2, 'max_tokens': 0}, {'suffix_tokens': 0, 'tokens': 37}),
            (None, {'start': 0, 'max_tokens': 0}, {'suffix_tokens': 10, 'tokens': None}),
        ],
    )
    async def test_count_tokens_tool_cost_and_suffix_budget(self, model_run, reasoning_level, suffix, expected):
        """Price the actual input. Tools cost 27 tokens and belong only to the full request."""
        bills = []

        async def measure(model, messages, funcs, extra_args):
            assert getattr(model, 'reasoning_config_override', None) == (
                {'level': reasoning_level} if reasoning_level else None
            )
            assert extra_args == {'temperature': 0.7}
            contents = tuple(m.content for m in messages)
            tools = tuple(tool.name for tool in funcs)
            bills.append((contents, tools))
            return sum(map(len, contents)) + 27 * len(tools)

        model_run.model.provider.requester.count_tokens = measure
        model_run.model.model_entity.extra_args = {'temperature': 0.2}
        request = dict(
            model_run.request,
            messages=[{'role': 'user', 'content': 'hello'}, {'role': 'assistant', 'content': 'world'}],
            funcs=[self.search_tool()],
            extra_args={'temperature': 0.7},
            reasoning_level=reasoning_level,
        )
        expected_bills = []
        if suffix is not None:
            request['suffix'] = suffix
            expected_bills.append((('hello', 'world')[suffix['start'] :], ()))
        if expected['tokens'] is not None:
            expected_bills.append((('hello', 'world'), ('search',)))
        response = await model_run.count(request)
        assert response.code == 0
        assert response.data == expected
        assert sorted(bills) == sorted(expected_bills)
        assert getattr(model_run.model, 'reasoning_config_override', None) is None

    @pytest.mark.asyncio
    async def test_suffix_requester_mutations_do_not_change_full_count(self, model_run):
        async def measure(*, messages, extra_args, **kwargs):
            text = messages[-1].content[0].text
            factor = extra_args['settings']['factor']
            messages[-1].content[0].text = ''
            extra_args['settings']['factor'] = 0
            return len(messages) * len(text) * factor

        model_run.model.provider.requester.count_tokens = measure
        response = await model_run.count(
            {
                **model_run.request,
                'messages': [
                    {'role': 'assistant', 'content': 'old'},
                    {'role': 'user', 'content': [{'type': 'text', 'text': 'new'}]},
                ],
                'extra_args': {'settings': {'factor': 2}},
                'suffix': {'start': 1, 'max_tokens': 6},
            }
        )
        assert response.code == 0
        assert response.data == {'suffix_tokens': 6, 'tokens': 12}

    @pytest.mark.asyncio
    async def test_count_tokens_distinguishes_workspace_denial_from_tokenizer_failure(self, model_run):
        attempts = []

        async def unavailable(**kwargs):
            attempts.append(kwargs)
            raise RuntimeError('tokenizer offline')

        model_run.model.provider.requester.count_tokens = unavailable
        entity = model_run.model.model_entity
        entity.workspace_uuid = 'workspace-b'
        denied = await model_run.count(model_run.request)
        assert denied.code != 0 and denied.data['code'] == 'permission_denied'
        assert denied.message == 'LLM model belongs to another Workspace'
        assert not attempts

        entity.workspace_uuid = 'workspace-a'
        failed = await model_run.count(model_run.request)
        assert failed.code != 0 and failed.data['code'] == 'application_error'
        assert 'tokenizer offline' in failed.message
        assert attempts

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'suffix',
        [
            None,
            {},
            {'start': 0},
            {'start': 2, 'max_tokens': 5},
            {'start': -1, 'max_tokens': 5},
            {'start': 0, 'max_tokens': -1},
            {'start': True, 'max_tokens': 5},
            {'start': 0, 'max_tokens': False},
            {'start': '0', 'max_tokens': 5},
            {'start': 0, 'max_tokens': 1.0},
            {'start': 0, 'max_tokens': 5, 'extra': True},
        ],
    )
    async def test_count_tokens_rejects_invalid_suffix(self, model_run, suffix):
        response = await model_run.count(dict(model_run.request, suffix=suffix))
        assert response.code != 0
        assert not model_run.lookups

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'budget, start, tokens',
        [
            (17, 0, 17),
            (13, 1, 13),
            (9, 3, 5),  # The tool result fits here only if separated from its call.
            (4, 4, None),
            (0, 4, None),
        ],
    )
    async def test_count_tokens_history_search(self, model_run, budget, start, tokens):
        """Keep the longest affordable whole turns, regardless of probe order."""
        probes = []

        async def count(*, model, messages, funcs, extra_args):
            assert model.reasoning_config_override == {'level': 'minimal'}
            assert not funcs and not extra_args
            assert messages[-1].content[0].text == 'latest'
            assert messages[0].role != 'tool'
            probes.append(len(messages))
            # A requester that normalizes inputs in place must not affect the next probe.
            messages[-1].content[0].text = 'changed'
            extra_args['changed'] = True
            return 1 + 4 * len(messages)

        model_run.model.provider.requester.count_tokens = count
        response = await model_run.count(
            {
                **model_run.request,
                'messages': [
                    {'role': 'user', 'content': 'old'},
                    {
                        'role': 'assistant',
                        'tool_calls': [
                            {'type': 'function', 'id': 'a', 'function': {'name': 'echo', 'arguments': '{}'}}
                        ],
                    },
                    {'role': 'tool', 'tool_call_id': 'a', 'content': 'result'},
                    {'role': 'user', 'content': [{'type': 'text', 'text': 'latest'}]},
                ],
                'reasoning_level': 'minimal',
                'history_budget': budget,
            }
        )
        assert response.code == 0
        assert response.data == {'history_start': start, 'tokens': tokens}
        if not budget:
            assert not probes

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'fields',
        [
            {'history_budget': None},
            {'history_budget': True},
            {'history_budget': -1},
            {'history_budget': '5'},
            {'history_budget': 1.0},
            {'suffix': {'start': 0, 'max_tokens': 5}},
            {'funcs': [{'name': 'search'}]},
            {'extra_args': {'messages': []}},
            {'messages': [{'role': 'user', 'content': 'a'}] * 1025},
        ],
    )
    async def test_count_tokens_invalid_history_mode(self, model_run, fields):
        response = await model_run.count({**model_run.request, 'messages': [], 'history_budget': 5, **fields})
        assert response.code != 0
        assert not model_run.lookups

    @pytest.mark.asyncio
    async def test_count_tokens_history_rejects_media_before_refresh(self, model_run, monkeypatch):
        refresh, count = AsyncMock(), AsyncMock()
        monkeypatch.setattr('langbot.pkg.platform.image_urls.refresh_model_images', refresh)
        model_run.model.provider.requester.count_tokens = count
        response = await model_run.count(
            {
                **model_run.request,
                'messages': [{'role': 'user', 'content': [{'type': 'image_base64', 'image_base64': 'aA=='}]}],
                'history_budget': 5,
            }
        )
        assert response.code != 0 and 'text-only' in response.message
        refresh.assert_not_awaited()
        count.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('options', [{'suffix': {'start': 0, 'max_tokens': 5}}, {'history_budget': 5}])
    async def test_count_tokens_optional_modes_require_a_run(self, model_run, options):
        version = await model_run.actions[PluginToRuntimeAction.GET_LANGBOT_VERSION.value]({})
        assert 'llm.count_tokens_with_suffix' in version.data['api_features']
        assert 'llm.history_budget' in version.data['api_features']
        response = await model_run.count({'llm_model_uuid': 'tokenizer', 'messages': [], **options})
        assert response.code != 0
        assert response.data['code'] == 'permission_denied'
        assert 'run_id' in response.message
        assert not model_run.lookups

    @pytest.mark.asyncio
    @pytest.mark.parametrize('options', [{}, {'suffix': {'start': 0, 'max_tokens': 5}}, {'history_budget': 5}])
    async def test_count_tokens_rejects_model_without_operation(self, model_run, options):
        """The run grants generation for chat, token counting only for tokenizer."""
        response = await model_run.count(dict(model_run.request, llm_model_uuid='chat', **options))
        assert response.code != 0
        assert response.data['code'] == 'permission_denied'
        assert 'operation count_tokens' in response.message
        assert not model_run.lookups

    @pytest.mark.asyncio
    @pytest.mark.parametrize('name', ['knowledge', 'knowledge_document'])
    async def test_knowledge_tools_check_run_and_live_installation_grants(self, app, name):
        from langbot.pkg.agent.runner.session_registry import get_session_registry

        registry = get_session_registry()
        runtime_handler = make_handler(app)
        run_id = 'run_knowledge_writer'
        tool = {'tool_name': name, 'source': 'knowledge', 'source_id': name, 'operations': ['call']}
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=None,
            plugin_identity='test/runner',
            execution_query=self.query(),
            resources=make_agent_resources(
                models=[{'model_id': 'ranker', 'operations': ['rerank']}],
                tools=[tool],
                knowledge_bases=[{'kb_id': 'guide'}],
            ),
            knowledge_config={'rerank-model': 'ranker'},
            editable_knowledge_base_uuids=['guide'],
            processor_type='agent',
            processor_id='writer',
        )
        call = runtime_handler.actions[PluginToRuntimeAction.CALL_TOOL.value]
        args = {
            'run_id': run_id,
            'caller_plugin_identity': 'test/runner',
            'tool_name': name,
            'parameters': {'action': 'list', 'kb_uuid': 'guide'},
        }
        try:
            response = await call(dict(args))
            assert response.code == 0, response
            assert app.tool_mgr.execute_func_call.await_args.kwargs['source_ref'] == {
                'source': 'knowledge',
                'source_id': name,
            }
            if name == 'knowledge':
                app.test_plugin_installation.permission_grants = {'capabilities': ['knowledge.read']}
                denied = await call({**args, 'parameters': {'action': 'search', 'query_text': 'guide'}})
                assert denied.code != 0 and 'Reranking' in denied.message
            app.test_plugin_installation.permission_grants = {'capabilities': []}
            assert (await call(dict(args))).code != 0
            app.tool_mgr.execute_func_call.assert_awaited_once()
        finally:
            await registry.unregister(run_id)

    @pytest.mark.asyncio
    async def test_call_tool_passes_current_query(self, app):
        """CALL_TOOL passes the current Query back into tool execution."""
        from langbot.pkg.agent.runner.session_registry import get_session_registry

        run_id = 'run_proxy_call_tool_query'
        query = self.query()
        app.query_pool.cached_queries[903] = query

        registry = get_session_registry()
        await registry.unregister(run_id)
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=903,
            plugin_identity='test/runner',
            resources=make_agent_resources(
                tools=[
                    {
                        'tool_name': 'test/search',
                        'source': 'mcp',
                        'source_id': 'bound-mcp',
                    }
                ]
            ),
        )

        runtime_handler = make_handler(app)

        try:
            response = await runtime_handler.actions[PluginToRuntimeAction.CALL_TOOL.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'tool_name': 'test/search',
                    'parameters': {'q': 'langbot'},
                }
            )
        finally:
            await registry.unregister(run_id)

        assert response.code == 0
        assert getattr(query, '_agent_run_session')['run_id'] == run_id
        app.tool_mgr.execute_func_call.assert_awaited_once_with(
            name='test/search',
            parameters={'q': 'langbot'},
            query=query,
            source_ref={'source': 'mcp', 'source_id': 'bound-mcp'},
        )

    @pytest.mark.asyncio
    async def test_get_tool_detail_passes_frozen_source_ref(self, app):
        """GET_TOOL_DETAIL resolves only the implementation frozen for the run."""
        from langbot.pkg.agent.runner.session_registry import get_session_registry

        run_id = 'run_proxy_get_tool_detail_source'
        registry = get_session_registry()
        await registry.unregister(run_id)
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=None,
            plugin_identity='test/runner',
            resources=make_agent_resources(
                tools=[
                    {
                        'tool_name': 'test/search',
                        'source': 'mcp',
                        'source_id': 'bound-mcp',
                    }
                ]
            ),
        )
        runtime_handler = make_handler(app)

        try:
            response = await runtime_handler.actions[PluginToRuntimeAction.GET_TOOL_DETAIL.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'tool_name': 'test/search',
                }
            )
        finally:
            await registry.unregister(run_id)

        assert response.code == 0
        app.tool_mgr.get_tool_detail.assert_awaited_once_with(
            ANY,
            'test/search',
            source_ref={'source': 'mcp', 'source_id': 'bound-mcp'},
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('action', 'action_payload', 'manager_method'),
        [
            pytest.param(
                PluginToRuntimeAction.CALL_TOOL,
                {'parameters': {'q': 'langbot'}},
                'execute_func_call',
                id='call',
            ),
            pytest.param(
                PluginToRuntimeAction.GET_TOOL_DETAIL,
                {},
                'get_tool_detail',
                id='detail',
            ),
        ],
    )
    @pytest.mark.parametrize(
        'tool_resource',
        [
            pytest.param(
                {'tool_name': 'test/search', 'source_id': 'bound-mcp'},
                id='missing-source',
            ),
            pytest.param(
                {'tool_name': 'test/search', 'source': 'mcp'},
                id='missing-source-id',
            ),
            pytest.param(
                {'tool_name': 'test/search', 'source': 7, 'source_id': 'bound-mcp'},
                id='invalid-source-type',
            ),
            pytest.param(
                {'tool_name': 'test/search', 'source': 'mcp', 'source_id': 7},
                id='invalid-source-id-type',
            ),
            pytest.param(
                {'tool_name': 'test/search', 'source': 'mcp', 'source_id': None},
                id='unscoped-mcp-source',
            ),
            pytest.param(
                {'tool_name': 'test/search', 'source': 'plugin', 'source_id': None},
                id='unscoped-plugin-source',
            ),
            pytest.param(
                {'tool_name': 'test/search', 'source': 'builtin', 'source_id': 'unexpected'},
                id='builtin-source-id',
            ),
        ],
    )
    async def test_tool_actions_resolve_source_from_catalog_not_legacy_selection(
        self,
        app,
        action,
        action_payload,
        manager_method,
        tool_resource,
    ):
        """Installation grants use the trusted catalog rather than legacy tool preferences."""
        from langbot.pkg.agent.runner.session_registry import get_session_registry

        run_id = f'run_proxy_malformed_source_{action.value}'
        registry = get_session_registry()
        await registry.unregister(run_id)
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=None,
            plugin_identity='test/runner',
            resources=make_agent_resources(tools=[tool_resource]),
        )
        runtime_handler = make_handler(app)

        try:
            response = await runtime_handler.actions[action.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'tool_name': 'test/search',
                    **action_payload,
                }
            )
        finally:
            await registry.unregister(run_id)

        assert response.code == 0
        method = getattr(app.tool_mgr, manager_method)
        method.assert_awaited_once()
        assert method.await_args.kwargs['source_ref'] == {'source': 'mcp', 'source_id': 'bound-mcp'}

    @pytest.mark.asyncio
    async def test_call_tool_returns_error_when_host_denies_execution(self, app):
        """CALL_TOOL preserves the existing error response when a loader denies execution."""
        from langbot.pkg.agent.runner.session_registry import get_session_registry

        run_id = 'run_proxy_call_tool_denied'
        query = self.query()
        app.query_pool.cached_queries[907] = query
        app.tool_mgr.execute_func_call.side_effect = ToolExecutionDeniedError(
            'langbot_mcp_read_resource',
            'MCP resource agent reads are disabled',
        )
        registry = get_session_registry()
        await registry.unregister(run_id)
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=907,
            plugin_identity='test/runner',
            resources=make_agent_resources(
                tools=[
                    {
                        'tool_name': 'langbot_mcp_read_resource',
                        'source': 'mcp',
                        'source_id': None,
                    }
                ]
            ),
        )
        runtime_handler = make_handler(app)

        try:
            response = await runtime_handler.actions[PluginToRuntimeAction.CALL_TOOL.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'tool_name': 'langbot_mcp_read_resource',
                    'parameters': {'server_name': 'docs', 'uri': 'file:///README.md'},
                }
            )
        finally:
            await registry.unregister(run_id)

        assert response.code != 0
        assert 'Failed to execute tool langbot_mcp_read_resource' in response.message
        assert 'MCP resource agent reads are disabled' in response.message

    @pytest.mark.asyncio
    async def test_call_tool_and_get_tool_detail_log_leveled_exceptions(self, app, capsys):
        """CALL_TOOL and GET_TOOL_DETAIL emit structured ERROR tracebacks without raw stderr output."""
        import io
        import logging
        from langbot_plugin.utils.log import ServiceFormatter
        from langbot.pkg.agent.runner.session_registry import get_session_registry
        from tools.base.service_logs import records as parse_service_logs

        stream = io.StringIO()
        log_handler = logging.StreamHandler(stream)
        log_handler.setFormatter(ServiceFormatter('CORE'))
        logger = logging.Logger('test-tool-actions', level=logging.INFO)
        logger.addHandler(log_handler)
        app.logger = logger
        app.tool_mgr.execute_func_call.side_effect = RuntimeError('tool exploded')
        app.tool_mgr.get_tool_detail.side_effect = RuntimeError('detail lookup failed')

        run_id = 'run_proxy_tool_logging'
        app.query_pool.cached_queries[908] = self.query()
        registry = get_session_registry()
        await registry.unregister(run_id)
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=908,
            plugin_identity='test/runner',
            resources=make_agent_resources(
                tools=[
                    {
                        'tool_name': 'test/search',
                        'source': 'mcp',
                        'source_id': 'bound-mcp',
                    }
                ]
            ),
        )
        runtime_handler = make_handler(app)

        try:
            call_response = await runtime_handler.actions[PluginToRuntimeAction.CALL_TOOL.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'tool_name': 'test/search',
                    'parameters': {'q': 'hello'},
                }
            )
            detail_response = await runtime_handler.actions[PluginToRuntimeAction.GET_TOOL_DETAIL.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'tool_name': 'test/search',
                }
            )
        finally:
            await registry.unregister(run_id)

        assert call_response.code != 0
        assert call_response.message == 'Failed to execute tool test/search: tool exploded'
        assert detail_response.code != 0
        assert detail_response.message == 'Failed to get tool detail for test/search: detail lookup failed'
        assert capsys.readouterr().err == ''

        parsed = [rec for rec in parse_service_logs(stream.getvalue().splitlines(), 'core') if rec.level == 'ERROR']
        assert len(parsed) == 2
        assert 'Failed to execute tool test/search' in parsed[0].msg
        assert 'RuntimeError: tool exploded' in parsed[0].msg
        assert any('Traceback (most recent call last):' in line for line in parsed[0].continuation)
        assert 'Failed to get tool detail for test/search' in parsed[1].msg
        assert 'RuntimeError: detail lookup failed' in parsed[1].msg
        assert any('Traceback (most recent call last):' in line for line in parsed[1].continuation)

    @pytest.mark.asyncio
    async def test_call_tool_logs_expected_rejection_without_traceback(self, app, capsys):
        """CALL_TOOL keeps expected tool rejections at WARNING without a traceback."""
        import io
        import logging
        from langbot_plugin.utils.log import ServiceFormatter
        from langbot.pkg.agent.runner.session_registry import get_session_registry
        from tools.base.service_logs import records as parse_service_logs

        stream = io.StringIO()
        log_handler = logging.StreamHandler(stream)
        log_handler.setFormatter(ServiceFormatter('CORE'))
        logger = logging.Logger('test-tool-rejection-logging', level=logging.INFO)
        logger.addHandler(log_handler)
        app.logger = logger
        app.tool_mgr.execute_func_call.side_effect = ValueError('Path escapes the workspace boundary.')

        run_id = 'run_proxy_tool_rejection_logging'
        app.query_pool.cached_queries[909] = self.query()
        registry = get_session_registry()
        await registry.unregister(run_id)
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=909,
            plugin_identity='test/runner',
            resources=make_agent_resources(
                tools=[
                    {
                        'tool_name': 'read',
                        'source': 'builtin',
                        'source_id': None,
                    }
                ]
            ),
        )
        runtime_handler = make_handler(app)

        try:
            response = await runtime_handler.actions[PluginToRuntimeAction.CALL_TOOL.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'tool_name': 'read',
                    'parameters': {'path': '/outside'},
                }
            )
        finally:
            await registry.unregister(run_id)

        assert response.code != 0
        assert response.message == 'Failed to execute tool read: Path escapes the workspace boundary.'
        assert capsys.readouterr().err == ''

        parsed = list(parse_service_logs(stream.getvalue().splitlines(), 'core'))
        assert len(parsed) == 1
        assert parsed[0].level == 'WARN'
        assert parsed[0].msg == 'Tool read rejected: Path escapes the workspace boundary.'
        assert parsed[0].continuation == []

    @pytest.mark.asyncio
    async def test_call_tool_falls_back_to_host_execution_query(self, app):
        """Pure EBA runs use their Host-only Query when no cached Query exists."""
        from langbot.pkg.agent.runner.session_registry import get_session_registry

        run_id = 'run_proxy_call_tool_event_first'
        query = self.query()
        registry = get_session_registry()
        await registry.unregister(run_id)
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=None,
            plugin_identity='test/runner',
            resources=make_agent_resources(tools=[{'tool_name': 'exec', 'source': 'builtin', 'source_id': None}]),
            execution_query=query,
        )

        runtime_handler = make_handler(app)
        try:
            response = await runtime_handler.actions[PluginToRuntimeAction.CALL_TOOL.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'tool_name': 'exec',
                    'parameters': {'command': 'pwd'},
                }
            )
            assert getattr(query, '_agent_run_session')['run_id'] == run_id
        finally:
            await registry.unregister(run_id)

        assert response.code == 0
        assert getattr(query, '_agent_run_session', None) is None
        app.tool_mgr.execute_func_call.assert_awaited_once_with(
            name='exec',
            parameters={'command': 'pwd'},
            query=query,
            source_ref={'source': 'builtin', 'source_id': None},
        )

    @pytest.mark.asyncio
    async def test_pure_event_call_tool_exec_uses_native_host_path(self, app):
        """A pure EBA run can call authorized native exec through CALL_TOOL."""
        from langbot.pkg.agent.runner.execution_context import build_execution_query
        from langbot.pkg.agent.runner.host_models import AgentEventEnvelope
        from langbot.pkg.agent.runner.session_registry import get_session_registry
        from langbot.pkg.provider.tools.loaders.native import NativeToolLoader
        from langbot.pkg.provider.tools.toolmgr import ToolManager
        from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext
        from langbot_plugin.api.entities.builtin.runner.input import AgentInput

        event = AgentEventEnvelope(
            event_id='event-native-exec',
            event_type='message.received',
            source='platform',
            bot_id='bot-1',
            conversation_id='person_user-1',
            input=AgentInput(text='run pwd'),
            delivery=DeliveryContext(
                surface='platform',
                reply_target={'target_type': 'person', 'target_id': 'user-1'},
                platform_capabilities={'adapter': 'TestAdapter'},
            ),
        )
        query = build_execution_query(event, [], TEST_EXECUTION_CONTEXT)
        app.box_service = SimpleNamespace(
            available=True,
            get_backend_status=AsyncMock(return_value={'backend': {'available': True}}),
            execute_tool=AsyncMock(
                return_value={
                    'ok': True,
                    'session_id': 'lb-box-test',
                    'stdout': '/workspace\n',
                    'stderr': '',
                }
            ),
        )
        app.monitoring_service = None
        app.skill_mgr = None
        native_loader = NativeToolLoader(app)
        native_loader._backend_available = True
        tool_mgr = ToolManager(app)
        tool_mgr.native_tool_loader = native_loader
        tool_mgr.plugin_tool_loader = Mock()
        tool_mgr.mcp_tool_loader = Mock()
        tool_mgr.skill_tool_loader = Mock()
        tool_mgr.plugin_tool_loader.get_tool_catalog = AsyncMock(return_value=[])
        tool_mgr.mcp_tool_loader.get_tool_catalog = AsyncMock(return_value=[])
        tool_mgr.skill_tool_loader.get_tools = AsyncMock(return_value=[])
        app.tool_mgr = tool_mgr

        run_id = 'run_pure_event_native_exec'

        bind_run(run_context(query), make_binding(run_id, 'box', {}, run_id))
        registry = get_session_registry()
        await registry.unregister(run_id)
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=None,
            plugin_identity='test/runner',
            resources=make_agent_resources(tools=[{'tool_name': 'exec', 'source': 'builtin', 'source_id': None}]),
            execution_query=query,
        )

        runtime_handler = make_handler(app)
        try:
            response = await runtime_handler.actions[PluginToRuntimeAction.CALL_TOOL.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'tool_name': 'exec',
                    'parameters': {'command': 'pwd'},
                }
            )
        finally:
            await registry.unregister(run_id)

        assert response.code == 0
        assert response.data['result']['ok'] is True
        assert response.data['result']['stdout'] == '/workspace\n'
        app.box_service.execute_tool.assert_awaited_once_with(
            {'command': 'pwd'},
            query,
        )

    @pytest.mark.asyncio
    async def test_invoke_rerank_uses_authorized_model_and_extra_args(self, app):
        """INVOKE_RERANK validates run-scoped model access and merges model extra_args."""
        from langbot.pkg.agent.runner.session_registry import get_session_registry

        run_id = 'run_proxy_rerank_options'
        registry = get_session_registry()
        await registry.unregister(run_id)
        await registry.register(
            workspace_id='workspace-a',
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=904,
            plugin_identity='test/runner',
            resources=make_agent_resources(models=[{'model_id': 'rerank_001'}]),
        )

        provider = SimpleNamespace(
            invoke_rerank=AsyncMock(
                return_value=[
                    {'index': 0, 'relevance_score': 0.2},
                    {'index': 1, 'relevance_score': 0.9},
                ]
            ),
        )
        rerank_model = SimpleNamespace(
            model_entity=SimpleNamespace(extra_args={'top_n': 5, 'return_documents': False}),
            provider=provider,
        )
        app.model_mgr.get_rerank_model_by_uuid.return_value = rerank_model
        runtime_handler = make_handler(app)

        try:
            response = await runtime_handler.actions[PluginToRuntimeAction.INVOKE_RERANK.value](
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'rerank_model_uuid': 'rerank_001',
                    'query': 'hello',
                    'documents': ['a', 'b'],
                    'top_k': 1,
                    'extra_args': {'top_n': 2},
                }
            )
        finally:
            await registry.unregister(run_id)

        assert response.code == 0
        assert response.data['results'] == [{'index': 1, 'relevance_score': 0.9}]
        provider.invoke_rerank.assert_awaited_once()
        kwargs = provider.invoke_rerank.await_args.kwargs
        assert kwargs['extra_args'] == {'top_n': 2, 'return_documents': False}


@pytest.mark.parametrize(
    'case',
    [
        'valid',
        'expired',
        'plugin',
        'workspace',
        'permission',
        'shadowed',
        'native',
        'bot_removed',
        'adapter_replaced',
        'api_revoked',
    ],
)
async def test_reply_stream_authorization_is_run_and_workspace_scoped(case):
    from uuid import uuid4
    from langbot.pkg.agent.runner.session_registry import get_session_registry

    app = SimpleNamespace(logger=Mock(), _test_plugin_identity='test/runner')
    runtime_handler = make_handler(app)
    query = SimpleNamespace(
        **{
            field: getattr(TEST_EXECUTION_CONTEXT, field)
            for field in ('instance_uuid', 'workspace_uuid', 'placement_generation')
        }
    )
    if case == 'workspace':
        query.workspace_uuid = 'another-workspace'
    streams = SimpleNamespace(mock=True, apply=AsyncMock(return_value={'status': 'completed'}))
    if case in {'native', 'bot_removed', 'adapter_replaced', 'api_revoked'}:
        streams.mock = False
        streams.adapter = SimpleNamespace(get_supported_apis=lambda: [] if case == 'api_revoked' else ['send_message'])
        bot = (
            None
            if case == 'bot_removed'
            else SimpleNamespace(adapter=object() if case == 'adapter_replaced' else streams.adapter)
        )
        app.platform_mgr = SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=bot))
    registry = get_session_registry()
    run_id = str(uuid4())
    resources = make_agent_resources(
        tools=[]
        if case == 'permission'
        else [
            {
                'tool_name': 'event_reply',
                'operations': ['call'],
                'source': 'mcp' if case == 'shadowed' else 'platform',
                'source_id': 'event_reply',
            }
        ]
    )
    await registry.register(
        workspace_id='workspace-a',
        run_id=run_id,
        runner_id='plugin:test/runner/default',
        query_id=None,
        plugin_identity='other/plugin' if case == 'plugin' else 'test/runner',
        resources=resources,
        execution_query=query,
        reply_streams=streams,
    )
    try:
        if case == 'expired':
            await registry.unregister(run_id)
        response = await runtime_handler.actions[PluginToRuntimeAction.REPLY_STREAM.value](
            {
                'run_id': run_id,
                'caller_plugin_identity': 'test/runner',
                'stream_id': str(uuid4()),
                'operation': 'finish',
                'text': 'hello',
            }
        )
        if case in {'valid', 'native'}:
            assert response.code == 0
            streams.apply.assert_awaited_once()
        else:
            assert response.code != 0
            streams.apply.assert_not_awaited()
    finally:
        await registry.unregister(run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['allowed', 'disabled', 'wrong-target', 'wrong-plugin', 'expired', 'raw-send'])
async def test_public_platform_api_preserves_runner_authorization_and_mock(mode):
    app = Mock()
    app.logger = Mock()
    app.persistence_mgr.execute_async = AsyncMock(return_value=make_result(SimpleNamespace(uuid='bot')))
    from langbot.pkg.agent.runner.session_registry import get_session_registry
    from langbot.pkg.agent.runner.platform_tools import freeze_platform_context, build_platform_tool_resources
    from langbot.pkg.agent.runner.host_models import AgentEventEnvelope
    from langbot_plugin.api.entities.builtin.runner import AgentInput, DeliveryContext

    event = AgentEventEnvelope(
        event_id='api-event',
        event_type='message.received',
        source='webui',
        bot_id='bot',
        input=AgentInput(text='hello'),
        delivery=DeliveryContext(
            surface='webui',
            reply_target={'target_type': 'group', 'target_id': 'group'},
            platform_capabilities={'debug_mock': True, 'supported_apis': ['send_message']},
        ),
    )
    tools, _ = build_platform_tool_resources(event, [] if mode == 'disabled' else ['event_reply'], ['call'])
    registry = get_session_registry()
    run_id = 'public-platform-' + mode
    await registry.register(
        workspace_id='workspace-a',
        run_id=run_id,
        runner_id='plugin:test-author/test-plugin/runner',
        query_id=None,
        plugin_identity='other/plugin' if mode == 'wrong-plugin' else 'test-author/test-plugin',
        resources=make_agent_resources(tools=tools),
        bot_id='bot',
        platform_context=freeze_platform_context(event),
    )
    runtime_handler = make_handler(app)
    app.platform_mgr.get_bot_by_uuid = AsyncMock(side_effect=AssertionError('Mock must not send'))
    data = {
        'run_id': run_id,
        'context_tool': 'event_reply',
        'bot_uuid': 'bot',
        'action': 'send_message',
        'params': {
            'target_type': 'group',
            'target_id': 'other' if mode == 'wrong-target' else 'group',
            'message': [{'type': 'Plain', 'text': 'hello'}],
        },
    }
    action = PluginToRuntimeAction.CALL_PLATFORM_API
    if mode not in {'wrong-target', 'raw-send'}:
        data['params'].pop('target_type')
        data['params'].pop('target_id')
    if mode == 'raw-send':
        send_message = AsyncMock(return_value={'message_id': 'sent'})
        app.platform_mgr.get_bot_by_uuid = AsyncMock(
            return_value=SimpleNamespace(adapter=SimpleNamespace(send_message=send_message))
        )
        action = PluginToRuntimeAction.SEND_MESSAGE
        data = {
            'run_id': run_id,
            'bot_uuid': 'bot',
            'target_type': 'group',
            'target_id': 'group',
            'message_chain': data['params']['message'],
        }
    if mode == 'expired':
        await registry.unregister(run_id)
    try:
        result = await runtime_handler.actions[action.value](data)
    finally:
        await registry.unregister(run_id)
    if mode == 'raw-send':
        assert result.code == 0, result.message
        assert result.data['result'] == {'message_id': 'sent'}
        send_message.assert_awaited_once()
        assert send_message.await_args.args[:2] == ('group', 'group')
        app.platform_mgr.get_bot_by_uuid.assert_awaited_once_with(TEST_EXECUTION_CONTEXT, 'bot')
    elif mode == 'allowed':
        assert result.code == 0, result.message
        assert result.data['result']['mock'] is True
    else:
        assert result.code != 0
    if mode != 'raw-send':
        app.platform_mgr.get_bot_by_uuid.assert_not_awaited()


@pytest.mark.asyncio
async def test_embedding_api_rejects_model_outside_runner_grants():
    from langbot.pkg.agent.runner.session_registry import get_session_registry

    app = Mock()
    app.logger = Mock()
    app.model_mgr.get_embedding_model_by_uuid = AsyncMock()
    runtime_handler = make_handler(app)
    registry = get_session_registry()
    run_id = 'embedding-ungranted'
    await registry.register(
        workspace_id='workspace-a',
        run_id=run_id,
        runner_id='plugin:test-author/test-plugin/runner',
        query_id=None,
        plugin_identity='test-author/test-plugin',
        resources=make_agent_resources(),
    )
    try:
        response = await runtime_handler.actions[PluginToRuntimeAction.INVOKE_EMBEDDING.value](
            {'run_id': run_id, 'embedding_model_uuid': 'outside-grants', 'texts': ['hello']}
        )
    finally:
        await registry.unregister(run_id)
    assert response.code != 0
    assert 'not authorized' in response.message
    app.model_mgr.get_embedding_model_by_uuid.assert_not_awaited()


@pytest.fixture
async def knowledge_host(monkeypatch, projected_app, plugin_db):
    from langbot.pkg.agent.runner import session_registry
    from langbot.pkg.entity.persistence.rag import File, KnowledgeBase
    from langbot.pkg.rag.knowledge.kbmgr import RAGManager

    registry = session_registry.AgentRunSessionRegistry()
    monkeypatch.setattr(session_registry, '_global_registry', registry)
    app = SimpleNamespace(
        logger=Mock(),
        persistence_mgr=projected_app.persistence_mgr,
        plugin_connector=SimpleNamespace(
            require_workspace_context=AsyncMock(side_effect=lambda context: context),
            call_rag_retrieve=AsyncMock(
                return_value={
                    'results': [
                        {
                            'id': 'document-a',
                            'content': [{'type': 'text', 'text': 'selected document'}],
                            'metadata': {},
                            'distance': 0.1,
                        }
                    ]
                }
            ),
        ),
    )
    runtime = make_handler(app)
    app.workspace_service = projected_app.workspace_service
    app.rag_mgr = RAGManager(app)
    connection = await plugin_db.connection()
    await connection.run_sync(KnowledgeBase.__table__.create)
    await connection.run_sync(File.__table__.create)
    for kb_id, workspace_uuid in [('kb-a', 'workspace-a'), ('kb-unselected', 'workspace-a'), ('kb-b', 'workspace-b')]:
        entity = KnowledgeBase(
            uuid=kb_id,
            workspace_uuid=workspace_uuid,
            name=kb_id,
            knowledge_engine_plugin_id='author/engine',
            collection_id=kb_id,
            retrieval_settings={},
        )
        plugin_db.add(entity)
    await plugin_db.commit()
    await app.rag_mgr.initialize()
    app.rag_mgr.get_knowledge_base_by_uuid = AsyncMock(wraps=app.rag_mgr.get_knowledge_base_by_uuid)
    return SimpleNamespace(app=app, runtime=runtime, registry=registry)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'action', [PluginToRuntimeAction.RETRIEVE_KNOWLEDGE, PluginToRuntimeAction.RETRIEVE_KNOWLEDGE_BASE]
)
@pytest.mark.parametrize('denial', [None, 'unselected', 'operation', 'expired', 'plugin'])
async def test_knowledge_actions_enforce_run_grants_before_resource_access(knowledge_host, action, denial):
    host = knowledge_host
    await host.registry.register(
        run_id='run-a',
        runner_id='plugin:test-author/test-plugin/runner',
        query_id=None,
        plugin_identity='other/plugin' if denial == 'plugin' else 'test-author/test-plugin',
        workspace_id='workspace-a',
        resources=make_agent_resources(
            knowledge_bases=[{'kb_id': 'kb-a', 'operations': ['list'] if denial == 'operation' else ['retrieve']}]
        ),
    )
    response = await host.runtime.actions[action.value](
        {
            'run_id': 'expired' if denial == 'expired' else 'run-a',
            'kb_id': 'kb-unselected' if denial == 'unselected' else 'kb-a',
            'query_text': 'hello',
        }
    )
    if denial is None:
        assert response.code == 0
        assert [item['id'] for item in response.data['results']] == ['document-a']
        host.app.plugin_connector.call_rag_retrieve.assert_awaited_once()
    else:
        assert response.code != 0
        assert (
            response.message
            == {
                'unselected': 'knowledge_base kb-unselected is not authorized for operation retrieve for this agent run',
                'operation': 'knowledge_base kb-a is not authorized for operation retrieve for this agent run',
                'expired': 'Run does not belong to this installation Workspace',
                'plugin': 'Run does not belong to this installation Workspace',
            }[denial]
        )
        assert response.data == {
            'code': 'permission_denied' if denial in {'expired', 'plugin'} else 'application_error'
        }
        host.app.rag_mgr.get_knowledge_base_by_uuid.assert_not_awaited()
        host.app.plugin_connector.call_rag_retrieve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'action', [PluginToRuntimeAction.RETRIEVE_KNOWLEDGE, PluginToRuntimeAction.RETRIEVE_KNOWLEDGE_BASE]
)
async def test_knowledge_actions_keep_foreign_runs_in_trusted_workspace(knowledge_host, action):
    host = knowledge_host
    await host.registry.register(
        run_id='run-b',
        runner_id='plugin:test-author/test-plugin/runner',
        query_id=None,
        plugin_identity='test-author/test-plugin',
        workspace_id='workspace-b',
        resources=make_agent_resources(knowledge_bases=[{'kb_id': 'kb-b'}]),
    )
    response = await host.runtime.actions[action.value](
        {'run_id': 'run-b', 'kb_id': 'kb-b', 'query_text': 'hello', 'workspace_uuid': 'workspace-b'}
    )
    assert response.code != 0
    assert response.message == 'Run does not belong to this installation Workspace'
    assert response.data == {'code': 'permission_denied'}
    host.app.rag_mgr.get_knowledge_base_by_uuid.assert_not_awaited()
    host.app.plugin_connector.call_rag_retrieve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'action', [PluginToRuntimeAction.RETRIEVE_KNOWLEDGE, PluginToRuntimeAction.RETRIEVE_KNOWLEDGE_BASE]
)
async def test_knowledge_retrieval_failure_is_logged(knowledge_host, action):
    host = knowledge_host
    await host.registry.register(
        run_id='run-a',
        runner_id='plugin:test-author/test-plugin/runner',
        query_id=None,
        plugin_identity='test-author/test-plugin',
        workspace_id='workspace-a',
        resources=make_agent_resources(knowledge_bases=[{'kb_id': 'kb-a'}]),
    )
    host.app.plugin_connector.call_rag_retrieve.side_effect = RuntimeError('embedding backend unavailable')
    response = await host.runtime.actions[action.value]({'run_id': 'run-a', 'kb_id': 'kb-a', 'query_text': 'hello'})
    assert response.code != 0
    assert 'embedding backend unavailable' in response.message
    warnings = [call.args[0] for call in host.app.logger.warning.call_args_list]
    assert any(
        'kb=kb-a' in line and 'engine=author/engine' in line and 'embedding backend unavailable' in line
        for line in warnings
    ), warnings


@pytest.mark.asyncio
@pytest.mark.parametrize('selected', [True, False])
@pytest.mark.parametrize('scope_source', ['preprocessed', 'custom_runner'])
async def test_pipeline_knowledge_action_enforces_query_scope(knowledge_host, selected, scope_source):
    from langbot.pkg.agent.runner.descriptor import RunnerDescriptor

    host = knowledge_host
    runner_id = 'plugin:custom/runner/default'
    query_context = ExecutionContext(
        instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1, bot_uuid='bot-a'
    )
    query = SimpleNamespace(
        _execution_context=query_context,
        instance_uuid='instance-a',
        workspace_uuid='workspace-a',
        placement_generation=1,
        variables={'_knowledge_base_uuids': ['kb-a']} if scope_source == 'preprocessed' else {},
        pipeline_config={
            'ai': {
                'runner': {'id': runner_id},
                'runner_config': {
                    runner_id: {'custom-kb-selector': ['kb-unselected' if scope_source == 'preprocessed' else 'kb-a']}
                },
            }
        },
        session=SimpleNamespace(launcher_type=SimpleNamespace(value='person'), launcher_id='conversation-a'),
        bot_uuid='bot-a',
        sender_id='user-a',
    )
    host.app.runner_registry = SimpleNamespace(
        get=AsyncMock(
            return_value=RunnerDescriptor(
                usages=['agent'],
                id=runner_id,
                source='plugin',
                label={'en_US': 'Custom Runner'},
                plugin_author='custom',
                plugin_name='runner',
                runner_name='default',
                config_schema=[{'name': 'custom-kb-selector', 'type': 'knowledge-base-multi-selector', 'default': []}],
                capabilities={'knowledge_retrieval': True},
                permissions={'knowledge_bases': ['list', 'retrieve']},
            )
        )
    )
    host.app.query_pool = SimpleNamespace(get_query=AsyncMock(return_value=query))
    response = await host.runtime.actions[PluginToRuntimeAction.RETRIEVE_KNOWLEDGE_BASE.value](
        {
            'query_uuid': 'query-a',
            'query_id': 1,
            'kb_id': 'kb-a' if selected else 'kb-unselected',
            'query_text': 'hello',
        }
    )
    host.app.query_pool.get_query.assert_awaited_once_with('workspace-a', 'query-a')
    if scope_source == 'custom_runner':
        host.app.runner_registry.get.assert_awaited_once_with(query_context, runner_id, None)
    else:
        host.app.runner_registry.get.assert_not_awaited()
    if selected:
        assert response.code == 0
        assert [item['id'] for item in response.data['results']] == ['document-a']
        host.app.plugin_connector.call_rag_retrieve.assert_awaited_once()
    else:
        assert response.code != 0
        assert 'not configured for this pipeline' in response.message
        host.app.rag_mgr.get_knowledge_base_by_uuid.assert_not_awaited()
        host.app.plugin_connector.call_rag_retrieve.assert_not_awaited()


PROXY_BOT_UUID = 'websocket-proxy-bot'


def make_proxy_runtime(send_result=None):
    from langbot.pkg.entity.persistence import bot as persistence_bot

    return SimpleNamespace(
        bot_entity=persistence_bot.Bot(
            uuid=PROXY_BOT_UUID,
            workspace_uuid='workspace-a',
            name='WebSocket',
            description='',
            adapter='websocket',
            adapter_config={'secret': 'must-not-leak'},
            enable=True,
        ),
        adapter=SimpleNamespace(
            bot_account_id='websocketbot',
            send_message=AsyncMock(return_value=send_result or {'message_id': 'sent'}),
        ),
    )


def make_proxy_app(live: bool):
    app = Mock()
    app.logger = Mock()
    app.persistence_mgr.execute_async = AsyncMock(side_effect=AssertionError('proxy bot must not hit the bots table'))
    runtime = make_proxy_runtime()
    app.platform_mgr.has_websocket_proxy_bot = Mock(return_value=live)
    app.platform_mgr.get_bot_by_uuid = AsyncMock(return_value=runtime if live else None)
    app.bot_service.get_runtime_bot_info = AsyncMock(side_effect=AssertionError('proxy bot has no bots row'))
    return app, runtime


@pytest.mark.asyncio
@pytest.mark.parametrize('via', ['send_message', 'call_platform_api'])
async def test_plugin_send_message_reaches_live_websocket_proxy_bot(via):
    app, runtime = make_proxy_app(live=True)
    runtime_handler = make_handler(app)
    runtime_handler._record_plugin_send = AsyncMock()
    runtime_handler._resolve_origin_query = AsyncMock(return_value=None)
    chain = [{'type': 'Plain', 'text': 'hello'}]
    if via == 'send_message':
        action = PluginToRuntimeAction.SEND_MESSAGE
        data = {
            'bot_uuid': PROXY_BOT_UUID,
            'target_type': 'person',
            'target_id': 'websocket_p:s',
            'message_chain': chain,
        }
    else:
        action = PluginToRuntimeAction.CALL_PLATFORM_API
        data = {
            'bot_uuid': PROXY_BOT_UUID,
            'action': 'send_message',
            'params': {'target_type': 'person', 'target_id': 'websocket_p:s', 'message': chain},
        }

    result = await runtime_handler.actions[action.value](data)

    assert result.code == 0, result.message
    # Checked by both the installation authorization and the action guard.
    assert app.platform_mgr.has_websocket_proxy_bot.call_args_list == [(('workspace-a',),)] * 2
    app.platform_mgr.get_bot_by_uuid.assert_awaited_once_with(TEST_EXECUTION_CONTEXT, PROXY_BOT_UUID)
    runtime.adapter.send_message.assert_awaited_once()
    assert runtime.adapter.send_message.await_args.args[:2] == ('person', 'websocket_p:s')
    app.persistence_mgr.execute_async.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('evicted_after_authorization', [False, True])
async def test_plugin_send_message_rejects_websocket_proxy_bot_without_live_proxy(evicted_after_authorization):
    app, runtime = make_proxy_app(live=False)
    if evicted_after_authorization:
        app.platform_mgr.has_websocket_proxy_bot = Mock(side_effect=[True, False])
    runtime_handler = make_handler(app)

    result = await runtime_handler.actions[PluginToRuntimeAction.SEND_MESSAGE.value](
        {
            'bot_uuid': PROXY_BOT_UUID,
            'target_type': 'person',
            'target_id': 'websocket_p:s',
            'message_chain': [{'type': 'Plain', 'text': 'hello'}],
        }
    )

    assert result.code != 0
    expected = 'Bot with bot_uuid websocket-proxy-bot not found'
    assert result.message == (expected if evicted_after_authorization else 'Bot is not available in this Workspace')
    runtime.adapter.send_message.assert_not_awaited()
    app.persistence_mgr.execute_async.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('live', [True, False])
async def test_plugin_get_bot_info_for_websocket_proxy_bot(live):
    app, _ = make_proxy_app(live=live)
    runtime_handler = make_handler(app)

    result = await runtime_handler.actions[PluginToRuntimeAction.GET_BOT_INFO.value]({'bot_uuid': PROXY_BOT_UUID})

    app.bot_service.get_runtime_bot_info.assert_not_awaited()
    app.persistence_mgr.execute_async.assert_not_awaited()
    if not live:
        assert result.code != 0
        assert result.message == 'Bot is not available in this Workspace'
        return
    assert result.code == 0, result.message
    bot = result.data['bot']
    assert bot['uuid'] == PROXY_BOT_UUID
    assert bot['workspace_uuid'] == 'workspace-a'
    assert bot['adapter'] == 'websocket'
    assert bot['enable'] is True
    assert 'adapter_config' not in bot
    assert bot['adapter_runtime_values'] == {
        'bot_account_id': 'websocketbot',
        'webhook_url': None,
        'webhook_full_url': None,
        'extra_webhook_full_url': None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('action', [PluginToRuntimeAction.SEND_MESSAGE, PluginToRuntimeAction.GET_BOT_INFO])
async def test_persisted_bot_lookups_still_require_a_bots_row(action):
    app = Mock()
    app.logger = Mock()
    # Authorized while the row existed, deleted before the action guard ran.
    app.persistence_mgr.execute_async = AsyncMock(side_effect=[make_result(('deleted-bot',)), make_result(None)])
    app.platform_mgr.has_websocket_proxy_bot = Mock(side_effect=AssertionError('only for the proxy uuid'))
    app.platform_mgr.get_bot_by_uuid = AsyncMock(side_effect=AssertionError('must stop at the bots table'))
    app.bot_service.get_runtime_bot_info = AsyncMock(side_effect=AssertionError('must stop at the bots table'))
    runtime_handler = make_handler(app)
    data = {'bot_uuid': 'deleted-bot'}
    if action == PluginToRuntimeAction.SEND_MESSAGE:
        data.update(target_type='group', target_id='g', message_chain=[{'type': 'Plain', 'text': 'x'}])

    result = await runtime_handler.actions[action.value](data)

    assert result.code != 0
    assert result.message == 'Bot with bot_uuid deleted-bot not found'
    assert app.persistence_mgr.execute_async.await_count == 2


@pytest.mark.asyncio
async def test_plugin_actions_reach_real_platform_manager_websocket_proxy():
    """End to end through the real PlatformManager proxy cache, per Workspace."""
    from langbot.pkg.platform.botmgr import PlatformManager

    sent = []

    class WebsocketAdapter:
        bot_account_id = 'websocketbot'

        def __init__(self, *_args, **_kwargs):
            pass

        def register_listener(self, *_args):
            pass

        async def send_message(self, target_type, target_id, message):
            sent.append((target_type, target_id, message))
            return {'message_id': 'sent'}

    app = Mock()
    app.logger = Mock()
    app.persistence_mgr.execute_async = AsyncMock(side_effect=AssertionError('proxy bot must not hit the bots table'))
    app.instance_config = SimpleNamespace(data={'system': {}})
    runtime_handler = make_handler(app)
    runtime_handler._record_plugin_send = AsyncMock()
    runtime_handler._resolve_origin_query = AsyncMock(return_value=None)
    manager = PlatformManager(app)
    manager.adapter_dict = {'websocket': WebsocketAdapter}
    app.platform_mgr = manager
    send = {
        'bot_uuid': PROXY_BOT_UUID,
        'target_type': 'person',
        'target_id': 'websocket_p:s',
        'message_chain': [{'type': 'Plain', 'text': 'hello'}],
    }

    # No debug session opened yet: nothing to address.
    result = await runtime_handler.actions[PluginToRuntimeAction.SEND_MESSAGE.value](send)
    assert result.code != 0 and sent == []

    # Another Workspace's proxy is not visible to this plugin.
    manager.websocket_proxy_bots['workspace-b'] = make_proxy_runtime()
    result = await runtime_handler.actions[PluginToRuntimeAction.SEND_MESSAGE.value](send)
    assert result.code != 0 and sent == []

    await manager.get_websocket_proxy_bot(TEST_EXECUTION_CONTEXT)
    result = await runtime_handler.actions[PluginToRuntimeAction.SEND_MESSAGE.value](send)
    assert result.code == 0, result.message
    assert [item[:2] for item in sent] == [('person', 'websocket_p:s')]

    info = await runtime_handler.actions[PluginToRuntimeAction.GET_BOT_INFO.value]({'bot_uuid': PROXY_BOT_UUID})
    assert info.code == 0, info.message
    assert info.data['bot']['workspace_uuid'] == 'workspace-a'
    assert info.data['bot']['adapter_runtime_values']['bot_account_id'] == 'websocketbot'
    app.persistence_mgr.execute_async.assert_not_awaited()


def test_lookup_is_bound_to_frozen_source_for_any_runner():
    from langbot.pkg.plugin.handler import _model_tools

    model = SimpleNamespace(model_entity=SimpleNamespace(abilities=[]))
    lookup = SimpleNamespace(name='knowledge')
    tools = [lookup, SimpleNamespace(name='echo')]
    grant = {'tool_name': 'knowledge', 'source': 'knowledge', 'source_id': 'knowledge', 'operations': ['call']}
    resources = {'tools': [grant]}
    session = {'runner_id': 'external', 'authorization': {'resources': resources}}
    assert _model_tools(model, tools, session) == [lookup]
    assert not _model_tools(model, tools, None)
    resources['tools'] = [{**grant, 'source': 'plugin'}]
    assert not _model_tools(model, tools, session)
    resources['tools'] = [grant, grant]
    assert not _model_tools(model, tools, session)
    resources['tools'] = [{**grant, 'operations': ['detail']}]
    assert not _model_tools(model, tools, session)
    model.model_entity.abilities = ['func_call']
    assert _model_tools(model, tools, session) == tools
