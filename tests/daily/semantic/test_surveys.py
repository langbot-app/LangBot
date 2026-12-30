"""Persist survey milestones and pending answers across retries and restarts."""

import asyncio
from contextlib import asynccontextmanager
import json

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.entity.persistence.metadata import Metadata, WorkspaceMetadata
from langbot.pkg.survey.manager import BOT_RESPONSE_COUNT_KEY, SURVEY_TRIGGERED_KEY
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.unit_tests.survey.test_survey_manager import Space, drain, make_manager, rows

pytestmark = pytest.mark.daily_semantic

WORKSPACES = ('studio', 'support')


@asynccontextmanager
async def _surveys():
    async with storage(Metadata, WorkspaceMetadata) as manager:
        with pytest.MonkeyPatch.context() as patch:
            yield manager.get_db_engine(), Space(patch)


@pytest.mark.contract('semantic_survey_milestones')
@semantic_examples
@given(
    offsets=st.tuples(st.integers(1, 5), st.integers(1, 5)),
    bursts=st.lists(st.tuples(st.sampled_from(WORKSPACES), st.integers(1, 4)), min_size=1, max_size=6),
)
@example(offsets=(2, 1), bursts=[('studio', 1), ('support', 3), ('studio', 2), ('support', 1)])
async def test_milestones_count_concurrent_successes_once_across_restarts(offsets, bursts):
    thresholds = dict(zip(WORKSPACES, (20, 100), strict=True))
    counts = {ws: thresholds[ws] - offset for ws, offset in zip(WORKSPACES, offsets, strict=True)}
    expected = []
    async with _surveys() as (engine, space):
        space.survey = None
        async with engine.begin() as conn:
            for ws, count in counts.items():
                await conn.execute(
                    sa.insert(WorkspaceMetadata).values(workspace_uuid=ws, key=BOT_RESPONSE_COUNT_KEY, value=str(count))
                )
            await conn.execute(
                sa.insert(WorkspaceMetadata).values(
                    workspace_uuid='support', key=SURVEY_TRIGGERED_KEY, value='["bot_response_success_20"]'
                )
            )

        # Finish beyond both thresholds, even when the random prefix only touches one workspace.
        for ws, size in [*bursts, ('studio', 6), ('support', 6)]:
            manager = await make_manager(engine)
            await asyncio.gather(*(manager.record_bot_response_success(ws) for _ in range(size)))
            await drain(manager)
            if counts[ws] < thresholds[ws] <= counts[ws] + size:
                expected.append((ws, f'bot_response_success_{thresholds[ws]}'))
            counts[ws] = min(counts[ws] + size, 100)
            assert space.events() == expected
            saved = await rows(engine)
            for target, count in counts.items():
                assert int(saved[target, BOT_RESPONSE_COUNT_KEY]) == count
                assert sorted(json.loads(saved.get((target, SURVEY_TRIGGERED_KEY), '[]'))) == sorted(
                    f'bot_response_success_{n}' for n in (20, 100) if count >= n
                )


@pytest.mark.contract('semantic_survey_retries')
@semantic_examples
@given(
    actions=st.lists(
        st.tuples(
            st.sampled_from(WORKSPACES),
            st.sampled_from(('respond', 'dismiss')),
            st.sampled_from((503, 404, 200)),
            st.booleans(),
        ),
        min_size=1,
        max_size=8,
    )
)
@example(
    actions=[('studio', 'respond', 503, False), ('support', 'dismiss', 200, False), ('studio', 'respond', 200, False)]
)
@example(
    actions=[
        ('studio', 'dismiss', 200, True),
        ('support', 'respond', 404, True),
        ('studio', 'dismiss', 404, False),
        ('studio', 'respond', 404, False),
    ]
)
async def test_retrying_old_or_closed_surveys_only_clears_the_matching_prompt(actions):
    async with _surveys() as (engine, space):
        manager = await make_manager(engine)
        pending = {}
        events = []
        for event in ('first_bot_response_success', 'bot_response_success_20'):
            for ws in WORKSPACES:
                space.survey = {'survey_id': event, 'questions': [{'id': ws}]}
                await manager.trigger_event(ws, event)
                await drain(manager)
                pending[ws] = space.survey
                events.append((ws, event))

        for i, (ws, operation, status, stale) in enumerate(actions):
            manager = await make_manager(engine)
            survey = 'first_bot_response_success' if stale else 'bot_response_success_20'
            space.status = status
            before = len(space.requests)
            if operation == 'respond':
                answers = {'q': [ws, i, '重试']}
                ok = await manager.submit_response(ws, survey, answers, completed=bool(i % 2))
            else:
                ok = await manager.dismiss_survey(ws, survey)
            assert ok is (status == 200)
            assert len(space.requests) == before + 1
            url, body = space.requests[-1]
            assert url.endswith(f'/survey/{operation}')
            assert (body['workspace_id'], body['survey_id']) == (ws, survey)
            if operation == 'respond':
                assert body['answers'] == answers and body['completed'] is bool(i % 2)
            if not stale and (status == 200 or (operation == 'respond' and status == 404)):
                pending[ws] = None

            # Replaying an already recorded event cannot bring a dismissed prompt back.
            space.status = 200
            restarted = await make_manager(engine)
            await restarted.trigger_event(ws, survey)
            await drain(restarted)
            assert space.events() == events
            for target in WORKSPACES:
                assert await manager.get_pending_survey(target) == pending[target]
                assert await restarted.get_pending_survey(target) == pending[target]
