"""Scoped context reset markers, independent of retained monitoring history."""

import hashlib
import json
import datetime
import uuid

import sqlalchemy as sa

from ...entity.persistence.runner_state import RunnerState

HOST_RESET_RUNNER = '__langbot_context_reset__'


async def reset_conversation(ap, query, conversation_id=None):
    from .query_entry_adapter import QueryEntryAdapter

    conversation_id = conversation_id or QueryEntryAdapter._build_conversation_context(query).conversation_id
    async with ap.persistence_mgr.tenant_uow(query.workspace_uuid):
        await reset_runner_context(ap.persistence_mgr, query.workspace_uuid, query.bot_uuid, conversation_id)
    session = getattr(query, 'session', None)
    if session is None:
        sess_mgr = getattr(ap, 'sess_mgr', None)
        if (
            sess_mgr is not None
            and hasattr(sess_mgr, 'get_session')
            and getattr(query, 'launcher_type', None) is not None
            and getattr(query, 'bot_uuid', None)
            and getattr(query, '_execution_context', None) is not None
        ):
            session = await sess_mgr.get_session(query)
    if session is not None:
        session.using_conversation = None
        session._command_model_uuid = None


def reset_scope(workspace, bot, conversation):
    return 'host-reset:' + hashlib.sha256(json.dumps([workspace, bot, conversation]).encode()).hexdigest()


async def reset_runner_context(persistence, workspace, bot, conversation):
    """Reset scoped Runner state and history visibility within the caller's transaction."""
    await persistence.execute_async(
        sa.delete(RunnerState).where(
            RunnerState.workspace_id == workspace,
            RunnerState.bot_id == bot,
            RunnerState.conversation_id == conversation,
            RunnerState.scope == 'conversation',
        )
    )
    await persistence.execute_async(
        sa.insert(RunnerState).values(
            runner_id=HOST_RESET_RUNNER,
            binding_identity=HOST_RESET_RUNNER,
            scope='conversation',
            scope_key=reset_scope(workspace, bot, conversation),
            state_key='generation',
            value_json=json.dumps(str(uuid.uuid4())),
            workspace_id=workspace,
            bot_id=bot,
            conversation_id=conversation,
            created_at=datetime.datetime.utcnow(),
        )
    )


async def get_reset_generation(engine, workspace, bot, conversation):
    if not all((workspace, bot, conversation)):
        return None
    async with engine.connect() as connection:
        value = (
            await connection.execute(
                sa.select(RunnerState.value_json).where(
                    RunnerState.scope_key == reset_scope(workspace, bot, conversation),
                    RunnerState.state_key == 'generation',
                    RunnerState.runner_id == HOST_RESET_RUNNER,
                )
            )
        ).scalar_one_or_none()
    return json.loads(value) if value else None


def active_history_condition(transcript):
    cutoff = (
        sa.select(sa.func.max(RunnerState.created_at))
        .where(
            RunnerState.runner_id == HOST_RESET_RUNNER,
            RunnerState.state_key == 'generation',
            RunnerState.workspace_id == transcript.workspace_id,
            RunnerState.bot_id == transcript.bot_id,
            RunnerState.conversation_id == transcript.conversation_id,
        )
        .correlate(transcript)
        .scalar_subquery()
    )
    return sa.or_(cutoff.is_(None), transcript.created_at > cutoff)
