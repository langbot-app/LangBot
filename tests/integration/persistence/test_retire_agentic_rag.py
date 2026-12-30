"""Transactional cutover on fresh production schemas, never against a shared schema."""

import datetime
import json
import os
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.rag import Chunk
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.core import app  # noqa: F401 - register related tables
from langbot.pkg.persistence.retire_agentic_rag import (
    AgentRun,
    Bot,
    KnowledgeBase,
    LegacyPipeline,
    LOCAL,
    OLD,
    PLUGINS,
    TOOL,
    migrate,
    plan,
)


def config():
    return {
        'ai': {
            'runner': {'id': LOCAL},
            'runner_config': {
                LOCAL: {
                    'knowledge-bases': ['kb'],
                    'model': {'primary': 'm'},
                    'enable-all-tools': False,
                    'tools': [TOOL, 'keep'],
                }
            },
        }
    }


def receipt():
    return {
        'processor_type': 'pipeline',
        'processor_id': 'p',
        'resources': {
            'models': [{'model_id': 'm', '_context': {'supports_tools': True}}],
            'knowledge_bases': [{'kb_id': 'kb', 'operations': ['retrieve', 'list']}],
            'tools': [{'tool_name': TOOL, 'source': 'plugin', 'source_id': OLD, 'operations': ['call']}],
        },
    }


@pytest.mark.parametrize('native', [None, True])
def test_standalone_agent_keeps_automatic_lookup_and_explicit_selection(native):
    agent = config()['ai']
    agent['allowed_tools'] = ['keep', TOOL]
    options = agent['runner_config'][LOCAL]
    if native is not None:
        options['knowledge-tool-enabled'] = native
    options['tools'] = []
    report = {'objects': [], 'manual': []}
    result = plan(
        'agent',
        {'uuid': 'a', 'config': agent},
        [],
        {'kb'},
        {'knowledge.read', 'plugin_tools'},
        receipt(),
        report,
    )
    assert not report['manual']
    assert result['allowed_tools'] == ['keep']
    assert agent['allowed_tools'] == ['keep', TOOL]
    migrated = result['runner_config'][LOCAL]
    assert migrated == options
    assert migrated['knowledge-bases'] == ['kb']
    assert report['objects'][0]['target'] == 'mixed'


@pytest.mark.parametrize('option', ['excluded', 'disabled'])
def test_conflicting_replacement_never_rewrites_explicit_settings(option):
    cfg = config()['ai']
    if option == 'excluded':
        cfg['excluded_tools'] = ['knowledge']
    else:
        cfg['runner_config'][LOCAL]['knowledge-tool-enabled'] = False
    report = {'objects': [], 'manual': []}
    assert (
        plan('agent', {'uuid': 'a', 'config': cfg}, [], {'kb'}, {'knowledge.read', 'plugin_tools'}, receipt(), report)
        is None
    )
    assert 'disabled or conflicting' in report['manual'][0]


@pytest.mark.parametrize('auto', [True, False])
def test_explicit_retrieval_mode_and_third_party_selectors_survive(auto):
    cfg = config()
    opts = cfg['ai']['runner_config'][LOCAL]
    opts['knowledge-auto-retrieve'] = auto
    opts['knowledge-tool-enabled'] = True
    report = {'objects': [], 'manual': []}
    snap = receipt()
    args = ['pipeline', {'uuid': 'p', 'config': cfg}, [], {'kb'}, {'knowledge.read', 'plugin_tools'}, snap, report]
    result = plan(*args)
    assert result['ai']['runner_config'][LOCAL] == {**opts, 'tools': ['keep']}
    snap['resources']['tools'][0]['source_id'] = 'other/Docs'
    assert plan(*args) is None
    assert not report['manual']
    assert opts['tools'] == [TOOL, 'keep']


def test_fallback_only_tool_does_not_disable_automatic_retrieval():
    cfg = config()
    opts = cfg['ai']['runner_config'][LOCAL]
    opts['model']['fallbacks'] = ['backup']
    snapshot = receipt()
    snapshot['resources']['models'][0]['_context']['supports_tools'] = False
    report = {'objects': [], 'manual': []}
    assert (
        plan('pipeline', {'uuid': 'p', 'config': cfg}, [], {'kb'}, {'knowledge.read', 'plugin_tools'}, snapshot, report)
        is None
    )
    assert 'fallback-only' in report['manual'][0]
    assert 'knowledge-auto-retrieve' not in opts


def test_planner_does_not_infer_authority_from_a_name():
    row = {'uuid': 'p', 'config': config()}
    snapshot = receipt()
    args = ['pipeline', row, [], {'kb'}, {'plugin_tools', 'knowledge.read'}, snapshot]
    report = {'objects': [], 'manual': []}
    snapshot['resources']['tools'][0]['source_id'] = 'other/Docs'
    assert plan(*args, report) is None
    assert report['objects'][-1]['reason'] == 'third-party tool'
    args[-1] = receipt()
    args[-1]['resources']['tools'].append({'tool_name': 'knowledge'})
    assert plan(*args, report) is None and 'conflicting' in report['manual'][-1]
    args[-1] = receipt()
    args[4] = {'knowledge.read'}
    assert plan(*args, report) is None
    args[4].add('plugin_tools')
    opts = row['config']['ai']['runner_config'][LOCAL]
    opts['tools'] = []
    assert plan(*args, report) is None
    opts['tools'] = [TOOL]
    opts['knowledge-bases'] = []
    assert plan(*args, report) is None
    opts['knowledge-bases'] = ['outside']
    assert plan(*args, report) is None and 'out-of-workspace' in report['manual'][-1]
    row['config']['ai']['runner']['id'] = 'external'
    assert plan(*args, report) is None and 'tools[0]' in report['manual'][-1]


@pytest.mark.parametrize(
    'backend',
    [
        'sqlite',
        pytest.param('postgres', marks=[pytest.mark.slow, pytest.mark.postgres, pytest.mark.contract('rag_cutover')]),
    ],
)
async def test_cutover(tmp_path, backend):
    pg = backend == 'postgres'
    url = os.getenv('TEST_POSTGRES_URL') if pg else f'sqlite+aiosqlite:///{tmp_path / "upgrade.db"}'
    if not url:
        pytest.skip('requires disposable TEST_POSTGRES_URL')
    schema = 'retire_' + uuid4().hex
    admin = engine = create_async_engine(url)
    try:
        if pg:
            async with admin.begin() as conn:
                await conn.execute(sa.text(f'CREATE SCHEMA {schema}'))
            engine = create_async_engine(url, connect_args={'server_settings': {'search_path': schema}})
        async with engine.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        async with engine.begin() as c:
            for ws in ['a', 'b']:
                await c.execute(sa.insert(Workspace).values(uuid=ws, instance_uuid='instance' + ws, name=ws, slug=ws))
                assert (await migrate(c, ws))['status'] == 'absent'
                for name, version in [('AgenticRAG', '0.1.8'), ('LocalAgent', '0.2.24')]:
                    permissions = {'capabilities': ['knowledge.read', 'plugin_tools']}
                    await c.execute(
                        PLUGINS.insert().values(
                            workspace_uuid=ws,
                            plugin_author='langbot-team',
                            plugin_name=name,
                            enabled=ws == 'a',
                            permission_grants=permissions,
                            permission_declaration=permissions,
                            install_info={'_manifest': {'metadata': {'version': version}}},
                        )
                    )
            await c.execute(
                sa.insert(KnowledgeBase).values(
                    workspace_uuid='a', uuid='kb', name='Manual', vector_index_state={'status': 'ready'}
                )
            )
            await c.execute(sa.insert(Chunk).values(workspace_uuid='a', uuid='chunk', text='unique'))
            await c.execute(
                sa.insert(LegacyPipeline).values(
                    workspace_uuid='a',
                    uuid='p',
                    name='chat',
                    description='',
                    stages=[],
                    for_version='4',
                    config=config(),
                )
            )
            await c.execute(
                sa.insert(AgentRun).values(
                    workspace_id='a',
                    run_id='probe',
                    runner_id=LOCAL,
                    agent_id='p',
                    status='running',
                    authorization_json=json.dumps(receipt()),
                )
            )
            assert (await migrate(c, 'a', 'apply'))['manual'][0] == 'drain unfinished runs'
            await c.execute(sa.update(AgentRun).values(status='completed'))
            route = {'id': 'r', 'target_type': 'pipeline', 'target_uuid': 'p'}
            for bot in ['one', 'two']:
                await c.execute(
                    sa.insert(Bot).values(
                        uuid=bot,
                        workspace_uuid='a',
                        name=bot,
                        description='',
                        adapter='test',
                        adapter_config={},
                        event_bindings=[route],
                    )
                )
            await c.execute(
                sa.update(Bot)
                .where(Bot.uuid == 'two')
                .values(event_bindings=[route, {**route, 'id': 'deny', 'policy': {'plugins': {'enable_all': False}}}])
            )
            for kind, cfg in [
                ('event_processor', {}),
                ('command_processor', {'plugin': {'id': 'example/welcome'}}),
                ('agent', {**config()['ai'], 'excluded_tools': [TOOL]}),
            ]:
                await c.execute(
                    sa.insert(Agent).values(workspace_uuid='a', uuid=kind, name=kind, kind=kind, config=cfg)
                )
            result = await migrate(c, 'a', 'apply')
            assert len(result['manual']) == 1, result
            assert 'split conflicting' in str(result['manual']), result
            assert result['objects'][0]['hooks'] == {'direct': True, 'one/r': True, 'two/r': True, 'two/deny': False}
            await c.execute(sa.update(Bot).values(event_bindings=[route]))
            await c.execute(sa.update(LegacyPipeline).values(config={**config(), 'prompt': 'use query_knowledge'}))
            assert 'pipeline.p.config.prompt' in (await migrate(c, 'a', 'apply'))['manual']
            await c.execute(sa.update(LegacyPipeline).values(config=config()))
            await c.execute(
                sa.update(AgentRun).values(created_at=datetime.datetime.now(datetime.UTC).replace(tzinfo=None))
            )
        with pytest.raises(RuntimeError, match='interrupt'):
            async with engine.begin() as c:
                assert (await migrate(c, 'a', 'apply'))['status'] == 'applied'
                raise RuntimeError('interrupt')
        async with engine.begin() as c:
            assert (await migrate(c, 'a'))['status'] == 'preview'
            assert (await migrate(c, 'a', 'apply'))['status'] == 'applied'
        await engine.dispose()
        async with engine.begin() as c:
            assert (await migrate(c, 'a', 'apply'))['status'] == 'already applied'
            assert (await migrate(c, 'b', 'apply'))['status'] == 'inactive'
            current = await c.scalar(sa.select(LegacyPipeline.config))
            opts = current['ai']['runner_config'][LOCAL]
            assert 'knowledge-tool-enabled' not in opts and not opts['knowledge-auto-retrieve']
            assert opts['tools'] == ['keep'] and opts['knowledge-bases'] == ['kb']
            assert await c.scalar(sa.select(KnowledgeBase.vector_index_state)) == {'status': 'ready'}
            assert (await c.scalars(sa.select(Chunk.text))).all() == ['unique']
            await c.execute(sa.update(LegacyPipeline).values(config={'later': True}))
            assert (await migrate(c, 'a', 'rollback'))['status'] == 'blocked'
            assert await c.scalar(sa.select(LegacyPipeline.config)) == {'later': True}
            await c.execute(sa.update(LegacyPipeline).values(config=current))
            assert (await migrate(c, 'a', 'rollback'))['status'] == 'rolled back'
            assert await c.scalar(sa.select(LegacyPipeline.config)) == config()
            assert await c.scalar(
                sa.select(PLUGINS.c.enabled).where(
                    PLUGINS.c.workspace_uuid == 'a', PLUGINS.c.plugin_name == 'AgenticRAG'
                )
            )
            assert not await c.scalar(
                sa.select(PLUGINS.c.enabled).where(
                    PLUGINS.c.workspace_uuid == 'b', PLUGINS.c.plugin_name == 'AgenticRAG'
                )
            )
    finally:
        await engine.dispose()
        if pg:
            async with admin.begin() as c:
                await c.execute(sa.text(f'DROP SCHEMA {schema} CASCADE'))
            await admin.dispose()
