"""Regenerating a structured text turn should equal undo followed by a fresh request."""

from hypothesis import example, given, strategies as st
import pytest
from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes

from langbot.pkg.entity.persistence.runner_state import RunnerState
from langbot.pkg.entity.persistence.transcript import Transcript
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.daily.semantic.retry_session import Chat
from tests.factories.message import friend_message_event, text_chain
from tests.unit_tests.agent.test_orchestrator_integration import TEST_CONTEXT

pytestmark = pytest.mark.daily_semantic


async def _regenerate(user, earlier, parts, *, retry):
    question = ''.join(parts)
    async with storage(Transcript, RunnerState) as db:
        chat = Chat(db)
        for number, text in enumerate(earlier):
            await chat.answer(user, text, f'earlier {number}')
        before = await chat.messages(user)
        if retry:
            await chat.store.append_transcript(
                None,
                'question',
                f'person_{user}',
                'user',
                chat.bot_id,
                TEST_CONTEXT.workspace_uuid,
                content='preview',
                content_json={'content': [{'type': 'text', 'text': part} for part in parts]},
            )
            await chat.store.append_transcript(
                None, 'reply', f'person_{user}', 'assistant', chat.bot_id, TEST_CONTEXT.workspace_uuid, 'old'
            )
            assert await chat.command(user, 'retry') == 'Regenerating reply'
        else:
            await chat.answer(user, question, 'old')
            assert await chat.command(user, 'undo') == 'Last turn removed'
            assert not chat.pool.queries
            chain = text_chain(question)
            await chat.pool.add_query(
                bot_uuid=chat.bot_id,
                launcher_type=LauncherTypes.PERSON,
                launcher_id=user,
                sender_id=user,
                message_event=friend_message_event(chain, sender_id=user),
                message_chain=chain,
                adapter=None,
                pipeline_uuid=chat.event._selected_route['target_uuid'],
                execution_context=TEST_CONTEXT,
            )
        request = await chat.take_request(user, retry=retry)
        assert await chat.messages(user) == before
        return before, request


@pytest.mark.contract('semantic_retry_equivalence')
@semantic_examples
@given(
    user=st.sampled_from(['alice', '群_2']),
    earlier=st.lists(st.sampled_from(['again', '再问', 'A B']), max_size=3),
    parts=st.lists(st.text(alphabet='A B再问\n_1', min_size=1, max_size=8), min_size=2, max_size=5),
)
@example(user='alice', earlier=['again', '再问'], parts=['再', '问'])
@example(user='群_2', earlier=['A B'], parts=['A', ' ', 'B'])
async def test_regenerating_split_text_matches_undo_and_resend(user, earlier, parts):
    direct = await _regenerate(user, earlier, parts, retry=False)
    assert direct[1].text == ''.join(parts)
    assert await _regenerate(user, earlier, parts, retry=True) == direct
