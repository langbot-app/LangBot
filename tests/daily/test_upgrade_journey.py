"""Carry populated 0066 SQLite tables through Alembic into a new Host's first turn."""

import contextlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.persistent_state_store import reset_persistent_state_store
from langbot.pkg.api.application.plugin_permissions import change_permissions
from langbot.pkg.api.authz import permissions_for_role
from langbot.pkg.api.context import ExecutionContext, PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.entity import persistence
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.entity.persistence.runner_state import RunnerState
from langbot.pkg.persistence.alembic_runner import get_alembic_current, get_alembic_head, run_alembic_upgrade
from langbot.pkg.utils import importutil
from tests.unit_tests.agent import test_orchestrator_integration as host

pytestmark = [pytest.mark.asyncio, pytest.mark.daily_journey, pytest.mark.contract('upgrade_journey')]


async def turn(engine, workspace, pipeline, prior, *, can_use_tools, remove_think, timeout):
    """Use the actual Host snapshot and ledger. The Runner transport is scripted."""
    async with AsyncSession(engine) as session:
        config = (
            await session.execute(
                sa.select(LegacyPipeline.config).where(
                    LegacyPipeline.workspace_uuid == workspace, LegacyPipeline.uuid == pipeline
                )
            )
        ).scalar_one()
    assert 'remove-think' not in config['output']['misc']

    async def installations(context, author, name):
        async with AsyncSession(engine) as session:
            setting = await session.get(PluginSetting, (context.workspace_uuid, author, name))
            assert setting.enabled and setting.tombstoned_at is None
            return setting, []

    async def respond(*, context, **_):
        requests.append(context)
        resumed = context['state']['conversation']['external.conversation_id']
        yield {
            'type': 'state.updated',
            'data': {'scope': 'conversation', 'key': 'external.conversation_id', 'value': resumed + '-next'},
        }
        yield {'type': 'message.completed', 'data': {'message': {'role': 'assistant', 'content': resumed}}}

    requests = []
    connector = host.FakePluginConnector()
    connector.runner_installations = installations
    connector.run_runner = respond
    app = host.FakeApplication(connector, engine)
    orchestrator = AgentRunOrchestrator(app, SimpleNamespace(get=AsyncMock(return_value=host.make_descriptor())))
    query = host.make_query()
    query.message_chain[0].id = f'message-{prior}'
    query.pipeline_uuid = pipeline
    query.pipeline_config = config
    query._execution_context = ExecutionContext(
        instance_uuid='instance-test', workspace_uuid=workspace, placement_generation=1
    )
    replies = [m.content async for m in orchestrator.run_from_query(query)]
    assert replies == [prior]
    (request,) = requests
    assert request['config']['remove-think'] is remove_think
    assert request['config']['timeout'] == timeout
    assert bool(request['resources']['tools']) is can_use_tools
    async with engine.connect() as conn:
        assert (
            await conn.execute(
                sa.select(AgentRun.workspace_id, AgentRun.status).where(AgentRun.run_id == request['run_id'])
            )
        ).one() == (workspace, 'completed')


async def test_first_turn_after_populated_upgrade(tmp_path):
    db = tmp_path / 'upgrade.db'
    url = f'sqlite+aiosqlite:///{db}'
    with contextlib.closing(sqlite3.connect(db)) as legacy:
        legacy.executescript(Path(__file__).with_name('fixtures').joinpath('runner_0066.sql').read_text())
        assert 'tombstoned_at' not in {row[1] for row in legacy.execute('PRAGMA table_info(plugin_settings)')}

    importutil.import_modules_in_pkg(persistence)
    engine = create_async_engine(url)
    try:
        assert await get_alembic_current(engine) == '0066_workflow_last_wait'
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await run_alembic_upgrade(engine)
        assert await get_alembic_current(engine) == get_alembic_head()
    finally:
        await engine.dispose()

    # Reopen without any cached Host state. Both workspaces use the same chat ID.
    reset_persistent_state_store()
    engine = create_async_engine(url)
    try:
        await turn(
            engine, 'workspace-test', 'pipeline_001', 'alpha-before', can_use_tools=True, remove_think=True, timeout=25
        )
        await turn(
            engine,
            'workspace-other',
            'pipeline_002',
            'beta-before',
            can_use_tools=False,
            remove_think=False,
            timeout=15,
        )
        # Revoke the existing grant on Alpha and continue the same conversation.
        async with AsyncSession(engine) as session, session.begin():
            setting = await session.get(PluginSetting, ('workspace-test', 'langbot-team', 'LocalAgent'))
            context = RequestContext(
                'instance-test',
                1,
                'revoke',
                'test',
                PrincipalContext(PrincipalType.ACCOUNT, account_uuid='admin'),
                WorkspaceContext('workspace-test', None, 'owner', permissions_for_role('owner')),
            )
            ap = SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=session.execute))
            await change_permissions(ap, context, setting, workspace_operations=[], capabilities=[], confirm=False)
        await turn(
            engine,
            'workspace-test',
            'pipeline_001',
            'alpha-before-next',
            can_use_tools=False,
            remove_think=True,
            timeout=25,
        )
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    sa.select(RunnerState.workspace_id, RunnerState.value_json)
                    .where(RunnerState.state_key == 'external.conversation_id')
                    .order_by(RunnerState.workspace_id)
                )
            ).all()
            assert [(ws, json.loads(value)) for ws, value in rows] == [
                ('workspace-other', 'beta-before-next'),
                ('workspace-test', 'alpha-before-next-next'),
            ]
    finally:
        reset_persistent_state_store()
        await engine.dispose()
