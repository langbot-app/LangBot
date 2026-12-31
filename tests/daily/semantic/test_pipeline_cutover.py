"""Follow legacy Chat migration into the next LocalAgent query and recovery after partial failure."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.agent.runner.binding_resolver import AgentBindingResolver
from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
from langbot.pkg.agent.runner.query_bridge import QueryRunBridge
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.api.http.service.pipeline_migration import PipelineMigrationService
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.entity.persistence.agent_interaction import AgentInteraction
from langbot.pkg.entity.persistence.model import LLMModel, ModelProvider
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.pipeline_migration import PipelineMigrationSnapshot
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.rag import KnowledgeBase
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState, WorkspaceMembership
from langbot.pkg.message_policy.manager import MessagePolicyManager
from langbot.pkg.pipeline.pipelinemgr import PipelineManager
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.factories import text_query
from tests.unit_tests.api.service import test_pipeline_migration as migration

pytestmark = pytest.mark.daily_semantic
WS = migration.WS
RUNNER = 'plugin:langbot-team/LocalAgent/default'
SPEC = json.loads(
    (Path(migration.__file__).parent / 'fixtures/pipeline_migration_local_schema.json').read_text(encoding='utf-8')
)


def _legacy(model, libraries, prompt):
    return {
        'ai': {
            'runner': {'runner': 'local-agent'},
            'local-agent': {
                'model': model,
                'prompt': prompt,
                'knowledge-bases': libraries,
                'enable-all-tools': False,
                'mcp-resource-agent-read-enabled': False,
            },
        }
    }


def _session(key, workspace=WS):
    return SimpleNamespace(workspace_uuid=workspace, using_conversation=SimpleNamespace(pipeline_uuid=key))


@asynccontextmanager
async def _host(sources, plugins=()):
    tables = (
        User,
        Workspace,
        WorkspaceMembership,
        WorkspaceExecutionState,
        LegacyPipeline,
        PipelineMigrationSnapshot,
        AgentInteraction,
        PluginSetting,
        LLMModel,
        ModelProvider,
        KnowledgeBase,
    )
    async with storage(*tables) as pm:
        engine = pm.get_db_engine()
        async with engine.begin() as conn:
            await conn.execute(
                sa.insert(User).values(
                    uuid='account',
                    user='writer@example.invalid',
                    normalized_email='writer@example.invalid',
                    password='unused',
                )
            )
            await conn.execute(
                sa.insert(Workspace).values(uuid=WS, instance_uuid='instance', name='Studio', slug='studio')
            )
            await conn.execute(
                sa.insert(ModelProvider).values(
                    uuid='provider',
                    workspace_uuid=WS,
                    name='Local',
                    requester='test',
                    base_url='https://synthetic.invalid',
                )
            )
            for name in ('a', 'b'):
                await conn.execute(
                    sa.insert(LLMModel).values(uuid=name, workspace_uuid=WS, name=name, provider_uuid='provider')
                )
                await conn.execute(sa.insert(KnowledgeBase).values(uuid=name, workspace_uuid=WS, name=name))
            await conn.execute(
                sa.insert(PluginSetting).values(
                    workspace_uuid=WS,
                    plugin_author='langbot-team',
                    plugin_name='LocalAgent',
                    enabled=True,
                    install_info={'version': '0.2.1'},
                )
            )
            for key, source in sources.items():
                await conn.execute(
                    sa.insert(LegacyPipeline).values(
                        uuid=key,
                        workspace_uuid=WS,
                        name=key,
                        description='Chat',
                        for_version='4.10',
                        stages=[],
                        config=source,
                        extensions_preferences={
                            'enable_all_plugins': False,
                            'plugins': [{'author': 'langbot-team', 'name': name} for name in plugins],
                        },
                    )
                )

        descriptor = RunnerDescriptor(
            id=RUNNER,
            source='plugin',
            label={},
            plugin_author='langbot-team',
            plugin_name='LocalAgent',
            runner_name='default',
            plugin_version='0.2.1',
            usages=['agent'],
            config_schema=SPEC['config'],
            capabilities=SPEC['capabilities'],
            permissions=SPEC['permissions'],
        )
        execution = ExecutionContext.from_request(migration.context())
        access = SimpleNamespace(
            workspace=SimpleNamespace(uuid=WS),
            execution=execution,
            membership=SimpleNamespace(uuid='membership', role='developer', projection_revision=0),
        )
        app = SimpleNamespace(
            persistence_mgr=pm,
            instance_config=SimpleNamespace(data={}),
            logger=Mock(),
            event_loop=asyncio.get_running_loop(),
            sess_mgr=SimpleNamespace(session_list=[]),
            workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=execution)),
            workspace_collaboration_service=SimpleNamespace(resolve_account_workspace=AsyncMock(return_value=access)),
            runner_registry=SimpleNamespace(list_runners=AsyncMock(return_value=[descriptor])),
        )
        app.pipeline_mgr = PipelineManager(app)
        await app.pipeline_mgr.initialize()
        app.message_policy_mgr = MessagePolicyManager(app)
        app.task_mgr = AsyncTaskManager(app)
        try:
            yield SimpleNamespace(m=migration.module(), ap=app, engine=engine, svc=PipelineMigrationService(app))
        finally:
            await app.task_mgr.wait_all()


async def _migrate(env, *ids):
    body = await migration.selection(env, ids)
    body['items'].sort(key=lambda item: ids.index(item['pipeline_uuid']))
    task = await migration.execute(env, body)
    return {row['pipeline_uuid']: row['state'] for row in task.task_context.metadata['results']}


async def _next_plan(env, key):
    pipeline = await env.ap.pipeline_mgr.get_pipeline_by_uuid(migration.context(), key)
    assert pipeline is not None
    context = pipeline.execution_context
    query = text_query(
        pipeline_uuid=key,
        pipeline_config={},
        instance_uuid=context.instance_uuid,
        workspace_uuid=WS,
        placement_generation=context.placement_generation,
    )
    # Delivery capabilities are read synchronously by the query bridge.
    query.adapter.get_supported_apis = Mock(return_value=[])
    object.__setattr__(query, '_execution_context', context)
    # Observe the same Query the first stage receives after policy and plugin binding.
    with patch.object(pipeline, 'process_query', new_callable=AsyncMock) as first_stage:
        await pipeline.run(query)
        first_stage.assert_awaited_once_with(query)
    return QueryRunBridge(AgentBindingResolver()).build_plan(query)


names = st.lists(st.sampled_from(['a', 'b', 'gone', 'retired']), unique=True, max_size=4)
prompts = st.text(alphabet='ab 中📦', min_size=1, max_size=14)


@pytest.mark.contract('semantic_cutover_query')
@semantic_examples
@given(
    libraries=names,
    model=st.sampled_from(['a', 'b']),
    prompt=prompts,
    plugins=st.lists(st.sampled_from(['Other', 'LocalAgent', 'Calendar']), unique=True),
)
@example(libraries=['a', 'gone', 'b'], model='b', prompt='ready', plugins=['Other'])
@example(libraries=[], model='a', prompt='📦', plugins=['LocalAgent', 'Calendar'])
async def test_next_query_uses_the_published_binding_and_resets_only_matching_chats(libraries, model, prompt, plugins):
    source = _legacy(model, libraries, prompt)
    async with _host({'cut': source, 'other': source}, plugins) as env:
        sessions = [_session('cut'), _session('other'), _session('cut', migration.OTHER)]
        env.ap.sess_mgr.session_list = sessions
        assert await _migrate(env, 'cut') == {'cut': 'migrated'}
        configs, backups = await migration.rows(env)
        assert configs['other'] == source
        (backup,) = backups
        assert backup['source_snapshot']['config'] == source and backup['state'] == 'active'
        assert [s.using_conversation is None for s in sessions] == [True, False, False]
        plan = await _next_plan(env, 'cut')
        assert (plan.binding.runner_id, plan.binding.processor_id, plan.event.workspace_id) == (RUNNER, 'cut', WS)
        assert plan.binding.runner_config['model']['primary'] == model
        assert plan.binding.runner_config['prompt'] == [{'role': 'system', 'content': prompt}]
        assert plan.binding.resource_policy.allowed_kb_uuids == [k for k in libraries if k in {'a', 'b'}]
        expected = list(dict.fromkeys([*plugins, 'LocalAgent']))
        assert plan.bound_plugins == ['langbot-team/' + name for name in expected]


@pytest.mark.contract('semantic_cutover_activation')
@semantic_examples
@given(
    keep=st.lists(st.sampled_from(['a', 'b']), unique=True),
    slot=st.integers(0, 2),
    restore=st.booleans(),
    prompt=prompts,
)
@example(keep=['a'], slot=0, restore=True, prompt='A')
@example(keep=[], slot=1, restore=False, prompt='B')
async def test_retry_after_publication_failure_activates_only_the_committed_resources(keep, slot, restore, prompt):
    selection = list(keep)
    selection.insert(slot, 'gone')
    source = _legacy('a', selection, prompt)
    async with _host({'cut': source}) as env:
        session = _session('cut')
        env.ap.sess_mgr.session_list.append(session)
        with patch.object(env.ap.pipeline_mgr, 'publish_pipeline', side_effect=RuntimeError('offline')):
            assert await _migrate(env, 'cut') == {'cut': 'activation_pending'}
        assert session.using_conversation is not None
        saved, (pending,) = await migration.rows(env)
        assert pending['state'] == 'activation_pending'
        assert saved['cut']['ai']['runner_config'][RUNNER]['knowledge-bases'] == keep
        if restore:
            async with env.engine.begin() as conn:
                await conn.execute(sa.insert(KnowledgeBase).values(uuid='gone', workspace_uuid=WS, name='Back'))
        env.svc = PipelineMigrationService(env.ap)
        assert await _migrate(env, 'cut') == {'cut': 'migrated'}
        configs, (active,) = await migration.rows(env)
        assert configs == saved
        assert active['uuid'] == pending['uuid'] and active['state'] == 'active'
        assert active['source_snapshot']['config'] == source
        assert session.using_conversation is None
        plan = await _next_plan(env, 'cut')
        assert plan.binding.resource_policy.allowed_kb_uuids == keep


@pytest.mark.contract('semantic_cutover_partial')
@semantic_examples
@given(reverse=st.booleans(), broken=st.sampled_from(['left', 'right']), prompt=prompts)
@example(reverse=True, broken='right', prompt='later')
async def test_restoring_a_missing_model_retries_just_the_blocked_chat(reverse, broken, prompt):
    live = 'left' if broken == 'right' else 'right'
    sources = {live: _legacy('a', ['b'], 'first'), broken: _legacy('missing', ['a'], prompt)}
    async with _host(sources) as env:
        sessions = {k: _session(k) for k in sources}
        env.ap.sess_mgr.session_list = list(sessions.values())
        assert await _migrate(env, *sorted(sources, reverse=reverse)) == {live: 'migrated', broken: 'blocked'}
        configs, (active,) = await migration.rows(env)
        assert configs[broken] == sources[broken]
        assert active['pipeline_uuid'] == live and active['state'] == 'active'
        assert sessions[live].using_conversation is None and sessions[broken].using_conversation is not None
        assert (await _next_plan(env, live)).binding.runner_config['model']['primary'] == 'a'
        async with env.engine.begin() as conn:
            await conn.execute(
                sa.insert(LLMModel).values(uuid='missing', workspace_uuid=WS, name='Back', provider_uuid='provider')
            )
        assert await _migrate(env, broken) == {broken: 'migrated'}
        configs_after, history = await migration.rows(env)
        assert configs_after[live] == configs[live]
        assert sorted(row['pipeline_uuid'] for row in history) == ['left', 'right']
        assert sessions[broken].using_conversation is None
        assert (await _next_plan(env, broken)).binding.runner_config['model']['primary'] == 'missing'
