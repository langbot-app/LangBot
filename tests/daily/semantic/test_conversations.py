"""Check the actual model history, search results and retry selection after edits."""

from types import SimpleNamespace

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.agent.runner.transcript_store import TranscriptStore
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.entity.errors.platform import SessionBusyError
from langbot.pkg.entity.persistence.agent_interaction import AgentInteraction
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.monitoring import MonitoringMessage
from langbot.pkg.entity.persistence.runner_state import RunnerState
from langbot.pkg.entity.persistence.transcript import Transcript
from langbot.pkg.utils.constants import WEBSOCKET_PROXY_BOT_UUID
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage

pytestmark = pytest.mark.daily_semantic


@pytest.mark.contract('semantic_debug_reset')
@semantic_examples
@given(
    tab=st.text(alphabet='abc-0123', min_size=1, max_size=10),
    mode=st.sampled_from(('group', 'person')),
    busy=st.sampled_from((None, 'queued', 'running', 'claimed', 'created')),
    member_busy=st.booleans(),
    resets=st.integers(1, 3),
)
@example(tab='a', mode='group', busy='running', member_busy=True, resets=2)
@example(tab='a-1', mode='person', busy=None, member_busy=False, resets=1)
async def test_debug_reset_changes_only_idle_target_histories_and_preserves_stored_rows(
    tab, mode, busy, member_busy, resets
):
    bot = WEBSOCKET_PROXY_BOT_UUID
    group = f'websocketgroup_p:{tab}'
    sender = f'websocket_p:{tab}'
    shared, member = f'group_{group}', f'groupmember_{len(group)}_{group}_{sender}'
    private = f'person_{sender}'
    targets = [shared, member] if mode == 'group' else [private]
    scopes = [
        ('studio', bot, private),
        ('studio', bot, shared),
        ('studio', bot, member),
        ('studio', bot, f'{targets[0]}-next'),
        ('other', bot, targets[0]),
        ('studio', 'other-bot', targets[0]),
    ]
    expected = {scope: [] for scope in scopes}
    async with storage(Transcript, RunnerState, AgentRun, MonitoringMessage, AgentInteraction) as db:
        service = MonitoringService(SimpleNamespace(persistence_mgr=db))
        engine = db.get_db_engine()
        inserted = 0

        async def send(scope, text):
            nonlocal inserted
            ws, source, dialog = scope
            for role in ('user', 'assistant'):
                content = f'turn {text} {role}'
                await TranscriptStore(engine).append_transcript(
                    None, str(inserted), dialog, role, bot_id=source, workspace_id=ws, content=content
                )
                expected[scope].append((role, content))
                inserted += 1

        async def verify():
            store = TranscriptStore(engine)
            for (ws, source, dialog), history in expected.items():
                messages = await store.get_legacy_provider_messages(dialog, bot_id=source, workspace_id=ws)
                assert [(msg.role, msg.content) for msg in messages] == history
                matches = await store.search_transcript(dialog, 'turn', bot_id=source, workspace_id=ws)
                assert [(m['role'], m['content']) for m in matches] == history[::-1]
            async with engine.connect() as conn:
                assert await conn.scalar(sa.select(sa.func.count()).select_from(Transcript)) == inserted

        for i, scope in enumerate(scopes):
            await send(scope, f'old-{i}')
        if busy:
            await db.execute_async(
                sa.insert(AgentRun).values(
                    run_id='active',
                    event_id='event',
                    agent_id='agent',
                    binding_id='binding',
                    runner_id='runner',
                    workspace_id='studio',
                    bot_id=bot,
                    conversation_id=targets[-1 if member_busy else 0],
                    status=busy,
                )
            )
            with pytest.raises(SessionBusyError):
                await service.reset_debug_chat_context('studio', 'p', mode, tab)
            await verify()
            await db.execute_async(sa.update(AgentRun).values(status='completed'))

        for i in range(resets):
            await service.reset_debug_chat_context('studio', 'p', mode, tab)
            for dialog in targets:
                scope = ('studio', bot, dialog)
                expected[scope].clear()
                await send(scope, f'new-{dialog}-{i}')
            await verify()


THREADS = (None, 'thread', 'thread-2')


@pytest.mark.contract('semantic_retry_turns')
@semantic_examples
@given(
    turns=st.lists(
        st.tuples(st.sampled_from(THREADS), st.sampled_from(('text', 'media', 'pending'))),
        min_size=1,
        max_size=8,
    ),
    retries=st.lists(st.sampled_from(THREADS), min_size=1, max_size=5),
)
@example(turns=[(None, 'text'), ('thread', 'text'), (None, 'media')], retries=[None, 'thread', None])
@example(turns=[(None, 'text'), ('thread', 'text'), (None, 'text')], retries=[None, None, None])
@example(turns=[('thread', 'text'), ('thread', 'pending')], retries=['thread', 'thread'])
async def test_text_retry_consumes_one_complete_turn_without_skipping_a_blocked_tail(turns, retries):
    async with storage(Transcript, RunnerState) as db:
        store = TranscriptStore(db.get_db_engine())
        stacks = {thread: [] for thread in THREADS}
        for i, (thread, kind) in enumerate(turns):
            parts = [{'type': 'text', 'text': '问题 '}, {'type': 'text', 'text': str(i)}]
            if kind == 'media':
                parts.append({'type': 'image_url'})
            scope = dict(bot_id='bot', workspace_id='studio', thread_id=thread)
            user = await store.append_transcript(
                None, f'user-{i}', 'person_u', 'user', content_json={'role': 'user', 'content': parts}, **scope
            )
            ids = [user]
            if kind != 'pending':
                ids.append(
                    await store.append_transcript(
                        None, f'answer-{i}', 'person_u', 'assistant', content=f'answer {i}', **scope
                    )
                )
            stacks[thread].append((kind, f'问题 {i}', ids))

        for thread in retries:
            result = await store.pop_last_turn('person_u', 'bot', 'studio', thread, require_text=True)
            stack = stacks[thread]
            if stack and stack[-1][0] == 'text':
                _, prompt, _ = stack.pop()
                assert result is not None and result.content == prompt
            else:
                assert result is None
            for target, remaining in stacks.items():
                page, *_ = await store.page_transcript(
                    'person_u',
                    bot_id='bot',
                    workspace_id='studio',
                    thread_id=target,
                    strict_thread=True,
                    direction='forward',
                    after_seq=0,
                )
                assert [row['transcript_id'] for row in page] == [item for _, _, ids in remaining for item in ids]
