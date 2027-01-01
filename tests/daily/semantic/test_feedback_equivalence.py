"""Compare directly linked ratings with out-of-order platform callbacks and revisions."""

from hypothesis import example, given, strategies as st
import pytest

from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_feedback_history import CHAT, ROUTE, USERS, _callback, _desk

pytestmark = pytest.mark.daily_semantic


async def _reports(votes, outcomes, repeats, *, platform):
    async with _desk() as (service, sources):
        for i in (1, 0) if platform else (0, 1):
            if platform:
                # The first delivery predates the stream mapping. A later callback supplies it.
                await _callback(service, i, 3 - votes[i])
                await _callback(service, i, votes[i], source=sources[i])
                for _ in range(repeats):
                    await _callback(service, i, votes[i], sparse=True)
            await service.update_message_status(CHAT, sources[i], outcomes[i])
            if not platform:
                await service.record_feedback(
                    CHAT, f'vote-{i}', votes[i], bot_id=CHAT.bot_uuid, message_id=sources[i], user_id=USERS[i]
                )

        filters = {'pipeline_ids': [ROUTE['pipeline_id']]}
        exported = await service.export_feedback(CHAT, **filters)
        views = {}
        for group in ('completed', 'failed'):
            selection = dict(**filters, execution_statuses=[group], mode='real')
            stats = await service.get_feedback_stats(CHAT, **selection)
            rows = []
            for offset in range(stats['total_feedback'] or 1):
                page, total = await service.get_feedback_list(CHAT, **selection, limit=1, offset=offset)
                assert total == stats['total_feedback']
                rows.extend((row['user_id'], row['feedback_type']) for row in page)
            views[group] = sorted(rows), stats['total_likes'], stats['total_dislikes']
        return views, sorted((row['user_id'], row['feedback_type']) for row in exported)


@pytest.mark.contract('semantic_feedback_equivalence')
@semantic_examples
@given(
    votes=st.lists(st.integers(1, 2), min_size=2, max_size=2),
    outcomes=st.lists(st.sampled_from(['success', 'error']), min_size=2, max_size=2),
    repeats=st.integers(0, 3),
)
@example(votes=[1, 2], outcomes=['success', 'error'], repeats=2)
async def test_late_platform_links_and_replays_preserve_execution_filtered_ratings(votes, outcomes, repeats):
    expected = {}
    for group, outcome in [('completed', 'success'), ('failed', 'error')]:
        selected = [
            (user, vote) for user, vote, result in zip(USERS, votes, outcomes, strict=True) if result == outcome
        ]
        numbers = [vote for _, vote in selected]
        expected[group] = selected, numbers.count(1), numbers.count(2)
    export = [(user, 'like' if vote == 1 else 'dislike') for user, vote in zip(USERS, votes, strict=True)]
    direct = await _reports(votes, outcomes, repeats, platform=False)
    assert direct == (expected, export)
    assert await _reports(votes, outcomes, repeats, platform=True) == direct
