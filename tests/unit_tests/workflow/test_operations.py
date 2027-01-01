from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.monitoring import MonitoringMessage
from langbot.pkg.entity.persistence.workspace import Workspace  # noqa: F401 - register the message foreign key target
from langbot.pkg.workflow.operations import history
from langbot.pkg.workflow.steps import run_step


@pytest.mark.parametrize('group, second', [('42', 'group_42'), ('A_b%', 'groupmember_4_A_b%_7')])
async def test_history_is_scoped_before_limiting(group, second):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    context = SimpleNamespace(workspace_uuid='w', bot_uuid='bot')
    session_id = f'group_{group}'
    runtime = SimpleNamespace(execution_context=context, session_id=session_id)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(MonitoringMessage.__table__.create)
            for index, (workspace, bot, session) in enumerate(
                [
                    ('w', 'bot', session_id),
                    ('w', 'bot', second),
                    ('other', 'bot', session_id),
                    ('w', 'bot', f'person_{group}'),
                    ('w', 'other', session_id),
                    ('w', 'bot', 'groupmember_4_a_b%_7'),
                ]
            ):
                await conn.execute(
                    sa.insert(MonitoringMessage).values(
                        id=str(index),
                        workspace_uuid=workspace,
                        bot_id=bot,
                        bot_name='Bot',
                        pipeline_id='',
                        pipeline_name='',
                        session_id=session,
                        timestamp=datetime(2026, 1, 1) + timedelta(seconds=index),
                        message_content=str(index),
                        status='success',
                        level='info',
                        user_name='Ada',
                    )
                )
            app = SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=conn.execute))
            result = await history({'scope': 'group', 'limit': 2}, app, runtime)
            assert result['text'] == 'Ada: 0\nAda: 1'
    finally:
        await engine.dispose()


async def test_knowledge_uses_workspace_context_and_retrieval_limit():
    context = SimpleNamespace(workspace_uuid='w')
    entry = SimpleNamespace(model_dump=lambda mode: {'id': 'first', 'content': [{'type': 'text', 'text': 'answer'}]})
    kb = SimpleNamespace(retrieve=AsyncMock(return_value=[entry, entry]))
    manager = SimpleNamespace(get_knowledge_base_by_uuid=AsyncMock(return_value=kb))
    result, _ = await run_step(
        'knowledge',
        {'kb_uuid': 'kb', 'query': 'question', 'top_k': 1},
        {},
        ap=SimpleNamespace(rag_mgr=manager),
        runtime=SimpleNamespace(execution_context=context),
        memory={},
        save_memory=None,
        history=[],
    )
    manager.get_knowledge_base_by_uuid.assert_awaited_once_with(context, 'kb')
    kb.retrieve.assert_awaited_once_with(context, 'question', settings={'top_k': 1, 'filters': {}})
    assert result == {'chunks': [{'id': 'first', 'text': 'answer'}], 'text': 'answer'}
