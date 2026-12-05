from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
import yaml
from langbot_plugin.api.entities.builtin.provider import session as provider_session
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.context_reset import get_reset_generation
from langbot.pkg.agent.runner.persistent_state_store import PersistentStateStore
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.runner_state import RunnerState
from langbot.pkg.persistence.session_summary_contract import conversation_scope


def _preproc_module():
    # Import pipelinemgr first so pipeline stages are registered without tripping
    # the stage <-> core.app circular import during isolated test collection.
    import_module('langbot.pkg.pipeline.pipelinemgr')
    return import_module('langbot.pkg.pipeline.preproc.preproc')


def _entities_module():
    return import_module('langbot.pkg.pipeline.entities')


def _conversation(created_at: datetime, updated_at: datetime | None = None):
    prompt = Mock()
    prompt.messages = []
    prompt.copy = Mock(return_value=Mock(messages=[]))

    return SimpleNamespace(
        uuid='existing-conversation-uuid',
        create_time=created_at,
        update_time=updated_at,
        prompt=prompt,
        messages=[],
    )


def _prompt_preprocessing_context(default_prompt=None, prompt=None):
    ctx = Mock()
    ctx.event.default_prompt = default_prompt or []
    ctx.event.prompt = prompt or []
    return ctx


async def _run_preprocessor(
    mock_app,
    sample_query,
    conversation,
    *,
    expire_time: int | None = 60,
    attach_session: bool = False,
    group_context: str | None = None,
    command_model_uuid: str | None = None,
):
    session = provider_session.Session(
        launcher_type=sample_query.launcher_type,
        launcher_id=sample_query.launcher_id,
        sender_id=sample_query.sender_id,
        bot_uuid=sample_query.bot_uuid,
    )
    if command_model_uuid is not None:
        session._command_model_uuid = command_model_uuid
    # Production expiry runs before process() assigns query.session, but after
    # get_conversation has stored the conversation on the cached session.
    if attach_session:
        session.using_conversation = conversation
        sample_query.session = None
    mock_app.sess_mgr.get_session = AsyncMock(return_value=session)
    mock_app.sess_mgr.get_conversation = AsyncMock(return_value=conversation)
    mock_app.plugin_connector.emit_event = AsyncMock(return_value=_prompt_preprocessing_context())

    runner = {'id': 'plugin:langbot-team/LocalAgent/default'}
    if expire_time is not None:
        runner['expire-time'] = expire_time
    if group_context is not None:
        runner['group-context'] = group_context
    sample_query.pipeline_config = {
        'ai': {
            'runner': runner,
            'runner_config': {
                'plugin:langbot-team/LocalAgent/default': {
                    'model': {'primary': '', 'fallbacks': []},
                    'prompt': [],
                },
            },
        },
        'trigger': {'misc': {'combine-quote-message': False}},
        'output': {'misc': {'exception-handling': 'show-hint'}},
    }
    # Same key get_session stores: conversation_scope is key[-1].
    object.__setattr__(
        session,
        '_langbot_session_key',
        (
            sample_query.instance_uuid,
            sample_query.workspace_uuid,
            sample_query.placement_generation,
            sample_query.bot_uuid,
            sample_query.launcher_type.value,
            conversation_scope(sample_query),
        ),
    )

    result = await _preproc_module().PreProcessor(mock_app).process(sample_query, 'PreProcessor')
    return result, session


@pytest.mark.asyncio
async def test_preprocessor_expires_conversation_from_last_update_time(mock_app, sample_query):
    conversation = _conversation(
        created_at=datetime.now() - timedelta(seconds=10),
        updated_at=datetime.now() - timedelta(seconds=120),
    )

    result, _session = await _run_preprocessor(mock_app, sample_query, conversation)

    assert result.result_type == _entities_module().ResultType.CONTINUE
    assert conversation.uuid is None
    assert conversation.update_time > datetime.now() - timedelta(seconds=5)
    assert result.new_query.variables['conversation_id'] is None


@pytest.mark.asyncio
async def test_preprocessor_keeps_conversation_when_last_update_is_not_expired(mock_app, sample_query):
    conversation = _conversation(
        created_at=datetime.now() - timedelta(seconds=120),
        updated_at=datetime.now() - timedelta(seconds=30),
    )

    result, _session = await _run_preprocessor(mock_app, sample_query, conversation)

    assert result.result_type == _entities_module().ResultType.CONTINUE
    assert conversation.uuid == 'existing-conversation-uuid'
    assert conversation.update_time > datetime.now() - timedelta(seconds=5)
    assert result.new_query.variables['conversation_id'] == 'existing-conversation-uuid'


def test_expire_time_metadata_lives_under_ai_runner_not_safety():
    # Use path relative to test file location for portability
    # test file: tests/unit_tests/pipeline/test_chat_session_limit.py
    # project root: 4 levels up
    project_root = Path(__file__).parent.parent.parent.parent
    metadata_dir = project_root / 'src' / 'langbot' / 'templates' / 'metadata' / 'pipeline'

    ai_meta = yaml.safe_load((metadata_dir / 'ai.yaml').read_text())
    # Safety settings moved to the bot message policy.
    safety_meta = yaml.safe_load((metadata_dir.parent / 'message-policy' / 'safety.yaml').read_text())

    ai_stage_names = [stage['name'] for stage in ai_meta['stages']]
    assert 'session-limit' not in ai_stage_names
    assert 'session-limit' not in [stage['name'] for stage in safety_meta['stages']]

    runner_stage = next(stage for stage in ai_meta['stages'] if stage['name'] == 'runner')
    expire_time = next(item for item in runner_stage['config'] if item['name'] == 'expire-time')
    assert 'Conversation expire time' in expire_time['label']['en_US']
    assert 'Session validity' not in expire_time['label']['en_US']


_LEGACY_CONVERSATION_UUID = 'legacy-uuid'
_EXTERNAL_CONVERSATION_ID = 'remote-alice'
_COMMAND_MODEL_UUID = 'command-model-uuid'
_GROUP_LAUNCHER_ID = 'room-42'
_GROUP_SENDER_ID = 'member-7'


def _apply_scope_case(sample_query, scope_case: str) -> str | None:
    """Point the query at a person, shared-group, or per-member group scope.

    Returns the pipeline ``group-context`` value the preprocessor should write.
    """
    if scope_case == 'person':
        return None
    sample_query.launcher_type = provider_session.LauncherTypes.GROUP
    sample_query.launcher_id = _GROUP_LAUNCHER_ID
    sample_query.sender_id = _GROUP_SENDER_ID
    if scope_case == 'group':
        return 'group'
    if scope_case == 'group_member':
        return None
    raise AssertionError(scope_case)


class _RunnerStatePersistence:
    def __init__(self, engine):
        self.engine = engine

    def get_db_engine(self):
        return self.engine

    @contextlib.asynccontextmanager
    async def tenant_uow(self, workspace):
        async with self.engine.begin() as conn:
            self.conn = conn
            yield

    async def execute_async(self, statement):
        return await self.conn.execute(statement)


async def _seed_external_conversation(engine, conversation_id: str, external_id: str) -> None:
    from unit_tests.agent.test_state_store import FakeBinding, FakeEventEnvelope, make_descriptor

    store = PersistentStateStore(engine)
    event = FakeEventEnvelope(
        workspace_id='test-workspace',
        bot_id='test-bot-uuid',
        conversation_id=conversation_id,
    )
    await store.apply_update_from_event(
        event,
        FakeBinding(),
        make_descriptor(),
        'conversation',
        'external.conversation_id',
        external_id,
        None,
    )


async def _external_conversation_id(engine, conversation_id: str):
    from unit_tests.agent.test_state_store import FakeBinding, FakeEventEnvelope, make_descriptor

    store = PersistentStateStore(engine)
    event = FakeEventEnvelope(
        workspace_id='test-workspace',
        bot_id='test-bot-uuid',
        conversation_id=conversation_id,
    )
    snapshot = await store.build_snapshot_from_event(event, FakeBinding(), make_descriptor())
    return snapshot['conversation'].get('external.conversation_id')


@pytest.mark.asyncio
@pytest.mark.parametrize('scope_case', ['person', 'group', 'group_member'])
@pytest.mark.parametrize(
    ('expire_time', 'idle_seconds', 'clears_runner_state'),
    [
        (60, 120, True),
        (0, 120, False),
        (None, 120, False),
        (60, 30, False),
    ],
)
async def test_preprocessor_expire_resets_seeded_runner_state(
    mock_app,
    sample_query,
    tmp_path,
    scope_case,
    expire_time,
    idle_seconds,
    clears_runner_state,
):
    group_context = _apply_scope_case(sample_query, scope_case)
    # conversation_scope reads pipeline_config. Stamp group-context the same way
    # the preprocessor will, then seed runner state under that id.
    runner = dict(sample_query.pipeline_config['ai']['runner'])
    if group_context is not None:
        runner['group-context'] = group_context
    ai = dict(sample_query.pipeline_config['ai'])
    ai['runner'] = runner
    sample_query.pipeline_config = {**sample_query.pipeline_config, 'ai': ai}
    scope_id = conversation_scope(sample_query)
    launcher_wide_id = f'{sample_query.launcher_type.value}_{sample_query.launcher_id}'
    if scope_case == 'group_member':
        assert scope_id.startswith('groupmember_')
        assert scope_id != launcher_wide_id
    else:
        assert scope_id == launcher_wide_id

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "runner-state.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _seed_external_conversation(engine, scope_id, _EXTERNAL_CONVERSATION_ID)
    await _seed_external_conversation(engine, _LEGACY_CONVERSATION_UUID, 'legacy-remote')
    mock_app.persistence_mgr = _RunnerStatePersistence(engine)

    conversation = _conversation(
        created_at=datetime.now() - timedelta(seconds=idle_seconds + 10),
        updated_at=datetime.now() - timedelta(seconds=idle_seconds),
    )
    conversation.uuid = _LEGACY_CONVERSATION_UUID

    try:
        result, session = await _run_preprocessor(
            mock_app,
            sample_query,
            conversation,
            expire_time=expire_time,
            attach_session=True,
            group_context=group_context,
            command_model_uuid=_COMMAND_MODEL_UUID,
        )
        looked_up = await _external_conversation_id(engine, scope_id)
        legacy = await _external_conversation_id(engine, _LEGACY_CONVERSATION_UUID)
        generation = await get_reset_generation(
            engine,
            'test-workspace',
            'test-bot-uuid',
            scope_id,
        )
        async with engine.connect() as conn:
            remaining_external_rows = (
                await conn.execute(
                    sa.select(RunnerState.state_key).where(
                        RunnerState.workspace_id == 'test-workspace',
                        RunnerState.bot_id == 'test-bot-uuid',
                        RunnerState.conversation_id == scope_id,
                        RunnerState.scope == 'conversation',
                        RunnerState.state_key == 'external.conversation_id',
                    )
                )
            ).all()
    finally:
        await engine.dispose()

    assert result.result_type == _entities_module().ResultType.CONTINUE
    assert legacy == 'legacy-remote'
    assert session._langbot_session_key[-1] == scope_id
    # get_session evicts the locked session when this marker disagrees with the
    # generation stored for session key[-1].
    assert getattr(session, '_context_generation', None) == generation
    if clears_runner_state:
        assert looked_up is None
        assert remaining_external_rows == []
        assert isinstance(generation, str) and generation
        assert session._context_generation == generation
        assert session.using_conversation is None
        assert session._command_model_uuid is None
        assert result.new_query.session.using_conversation is None
        assert getattr(result.new_query.session, '_command_model_uuid', None) is None
        assert conversation.uuid is None
    else:
        assert looked_up == _EXTERNAL_CONVERSATION_ID
        assert remaining_external_rows == [('external.conversation_id',)]
        assert generation is None
        assert getattr(session, '_context_generation', None) is None
        assert session.using_conversation is conversation
        assert session._command_model_uuid == _COMMAND_MODEL_UUID
        assert conversation.uuid == _LEGACY_CONVERSATION_UUID
