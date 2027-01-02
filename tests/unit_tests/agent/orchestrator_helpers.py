"""Shared fakes, builders, and fixtures for AgentRunOrchestrator tests."""

from __future__ import annotations

import asyncio
import datetime
import types
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
from langbot.pkg.agent.runner.persistent_state_store import reset_persistent_state_store
from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.api.http.context import ExecutionContext
from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.provider import message as provider_message
from langbot_plugin.api.entities.builtin.provider import session as provider_session
from langbot_plugin.api.entities.builtin.resource import tool as resource_tool

RUNNER_ID = 'plugin:langbot-team/LocalAgent/default'
TEST_CONTEXT = ExecutionContext(
    instance_uuid='instance-test',
    workspace_uuid='workspace-test',
    placement_generation=1,
)


class FakeLogger:
    def __init__(self):
        self.warnings: list[str] = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg, *args, **kwargs):
        self.warnings.append(str(msg))

    def error(self, msg):
        pass


class FakeVersionManager:
    def get_current_version(self):
        return 'test-version'


class FakeModel:
    def __init__(self, model_type: str = 'chat'):
        self.model_entity = types.SimpleNamespace(model_type=model_type)
        self.provider_entity = types.SimpleNamespace(name='fake-provider')


class FakeKnowledgeBase:
    def __init__(self, kb_id: str):
        self.kb_id = kb_id
        self.knowledge_base_entity = types.SimpleNamespace(kb_type='fake')

    def get_name(self):
        return f'KB {self.kb_id}'


class FakePluginConnector:
    is_enable_plugin = True

    def __init__(self, results=None, error: Exception | None = None, delay: float = 0):
        self.results = results or []
        self.error = error
        self.delay = delay
        self.delay_entered = asyncio.Event()
        self.calls: list[dict] = []
        self.contexts: list[dict] = []
        self.sessions_during_run: list[dict | None] = []

    async def run_runner(self, plugin_author, plugin_name, runner_name, context):
        self.calls.append(
            {
                'plugin_author': plugin_author,
                'plugin_name': plugin_name,
                'runner_name': runner_name,
            }
        )
        self.contexts.append(context)
        self.sessions_during_run.append(await get_session_registry().get(context['run_id']))

        if self.error:
            raise self.error

        for result in self.results:
            if self.delay:
                self.delay_entered.set()
                await asyncio.sleep(self.delay)
            yield result


class FakeRegistry:
    def __init__(self, descriptor: RunnerDescriptor):
        self.descriptor = descriptor
        self.calls: list[dict] = []

    async def get(self, context, runner_id, bound_plugins=None):
        self.calls.append(
            {
                'context': context,
                'runner_id': runner_id,
                'bound_plugins': bound_plugins,
            }
        )
        assert context.workspace_uuid == TEST_CONTEXT.workspace_uuid
        assert runner_id == self.descriptor.id
        return self.descriptor


class FakePersistenceManager:
    def __init__(self, db_engine: AsyncEngine):
        self._db_engine = db_engine

    def get_db_engine(self):
        return self._db_engine


class FakeApplication:
    def __init__(self, plugin_connector: FakePluginConnector, db_engine: AsyncEngine):
        self.logger = FakeLogger()
        self.ver_mgr = FakeVersionManager()
        self.box_service = types.SimpleNamespace(
            resolve_workspace_backend=AsyncMock(return_value=None),
            resolve_workspace_selection=AsyncMock(return_value={'backend': None, 'e2b': {}}),
        )
        self.plugin_connector = plugin_connector
        self.persistence_mgr = FakePersistenceManager(db_engine)

        self.model_mgr = types.SimpleNamespace(get_model_by_uuid=AsyncMock(return_value=FakeModel()))
        self.rag_mgr = types.SimpleNamespace(
            get_knowledge_base_by_uuid=AsyncMock(return_value=FakeKnowledgeBase('kb_001'))
        )
        self.skill_mgr = types.SimpleNamespace(
            reload_skills=AsyncMock(),
            get_skills=lambda context: {
                'demo': {
                    'name': 'demo',
                    'display_name': 'Demo Skill',
                    'description': 'Helps with demo tasks.',
                },
                'hidden': {
                    'name': 'hidden',
                    'display_name': 'Hidden Skill',
                    'description': 'Not bound to this pipeline.',
                },
            },
        )


class FakeConversation:
    uuid = 'conv_existing'
    create_time = datetime.datetime(2026, 5, 15, 12, 0, 0)


def make_descriptor() -> RunnerDescriptor:
    return RunnerDescriptor(
        usages=['agent'],
        id=RUNNER_ID,
        source='plugin',
        label={'en_US': 'Local Agent'},
        plugin_author='langbot-team',
        plugin_name='LocalAgent',
        runner_name='default',
        capabilities={
            'streaming': True,
            'tool_calling': True,
            'knowledge_retrieval': True,
            'skill_authoring': True,
        },
        permissions={
            'models': ['invoke', 'stream'],
            'tools': ['detail', 'call'],
            'knowledge_bases': ['list', 'retrieve'],
            'history': ['page', 'search'],
            'events': ['get', 'page'],
            'storage': ['plugin'],
        },
        config_schema=[
            {'name': 'model', 'type': 'model-fallback-selector'},
            {'name': 'knowledge-bases', 'type': 'knowledge-base-multi-selector', 'default': []},
        ],
    )


def make_query():
    async def fake_func(**kwargs):
        return kwargs

    message_chain = platform_message.MessageChain(
        [
            platform_message.Source(
                id='msg_001',
                time=datetime.datetime(2026, 5, 15, 12, 0, 0),
            ),
            platform_message.Plain(text='hello'),
            platform_message.File(name='spec.txt', url='https://example.com/spec.txt'),
        ]
    )
    sender = platform_entities.Friend(id='user_001', nickname='Alice', remark=None)
    message_event = platform_events.FriendMessage(sender=sender, message_chain=message_chain, time=1_784_098_800.0)
    session = types.SimpleNamespace(
        launcher_type=provider_session.LauncherTypes.PERSON,
        launcher_id='user_001',
        sender_id='user_001',
        using_conversation=FakeConversation(),
    )

    query = types.SimpleNamespace(
        query_id=1001,
        launcher_type=provider_session.LauncherTypes.PERSON,
        launcher_id='user_001',
        sender_id='user_001',
        message_event=message_event,
        message_chain=message_chain,
        bot_uuid='bot_001',
        pipeline_uuid='pipeline_001',
        pipeline_config={
            'ai': {
                'runner': {'id': RUNNER_ID},
                'runner_config': {
                    RUNNER_ID: {
                        'model': {'primary': 'model_primary', 'fallbacks': ['model_fallback']},
                        'knowledge-bases': ['kb_001'],
                        'timeout': 30,
                    },
                },
            },
        },
        session=session,
        messages=[],
        user_message=provider_message.Message(
            role='user',
            content=[
                provider_message.ContentElement.from_text('hello'),
                provider_message.ContentElement.from_file_url('https://example.com/spec.txt', 'spec.txt'),
            ],
        ),
        variables={
            '_pipeline_bound_plugins': ['langbot-team/LocalAgent'],
            '_fallback_model_uuids': ['model_fallback'],
            '_pipeline_bound_skills': ['demo'],
            '_host_tool_source_refs': {
                'langbot/test-tool/search': {
                    'source': 'plugin',
                    'source_id': 'langbot/test-tool',
                },
            },
            'public_param': 'visible',
        },
        use_llm_model_uuid='model_primary',
        use_funcs=[
            resource_tool.LLMTool(
                name='langbot/test-tool/search',
                human_desc='Search',
                description='Search test data',
                parameters={'type': 'object', 'properties': {'q': {'type': 'string'}}},
                func=fake_func,
            )
        ],
    )
    query._execution_context = TEST_CONTEXT
    return query


@pytest.fixture(autouse=True)
async def clean_agent_state(tmp_path):
    """Reset all singleton stores and create a test database engine."""
    from langbot.pkg.entity.persistence.base import Base

    reset_persistent_state_store()
    registry = get_session_registry()
    for session in await registry.list_active_runs():
        await registry.unregister(session['run_id'])

    # Use a per-test file-backed SQLite database rather than anonymous :memory:.
    # When a tight deadline cancels an aiosqlite write mid-flight, SQLAlchemy
    # invalidates the connection; a fresh :memory: connection loses all tables,
    # causing follow-up _finalize_run() writes to fail with "no such table".
    test_engine = create_async_engine(URL.create('sqlite+aiosqlite', database=str(tmp_path / 'orchestrator_test.db')))

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    yield test_engine

    for session in await registry.list_active_runs():
        await registry.unregister(session['run_id'])
    reset_persistent_state_store()
    await test_engine.dispose()
