"""Compare assistant feedback and paged conversation exports to a local history."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.authz import permissions_for_role
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service.assistant_records import AssistantRecords
from langbot.pkg.entity.persistence.assistant import AssistantConversation, AssistantTurn
from tests.daily.semantic import semantic_examples

pytestmark = pytest.mark.daily_semantic

OWNER = RequestContext(
    instance_uuid='local',
    placement_generation=1,
    request_id='review',
    auth_type='user-token',
    principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='alice'),
    workspace=WorkspaceContext('studio', None, 'owner', permissions_for_role('owner')),
)
START = datetime(2026, 1, 1, 23, 59, 59)
DIALOGS = ('orders', 'returns')


@asynccontextmanager
async def _history(ids, seconds):
    # Every generated sequence starts with its own database. Equal timestamps
    # are common, so deliberately insert in an order unrelated to the cursor.
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    schema = sa.MetaData()
    users = sa.Table('users', schema, sa.Column('uuid', sa.String, primary_key=True))
    workspaces = sa.Table('workspaces', schema, sa.Column('uuid', sa.String, primary_key=True))
    conversations = AssistantConversation.__table__.to_metadata(schema)
    turns = AssistantTurn.__table__.to_metadata(schema)
    owner = dict(account_uuid=OWNER.account_uuid, workspace_uuid=OWNER.workspace_uuid)
    rows = []
    for index, (key, second) in enumerate(zip(ids, seconds, strict=True)):
        start = START + timedelta(seconds=second)
        rows.append(
            dict(
                **owner,
                uuid=key,
                conversation_uuid=DIALOGS[index % 2],
                revision=index // 2 + 1,
                started_at=start,
                ended_at=start + timedelta(milliseconds=25),
                kind='message',
                status='ready',
                messages=[{'role': 'assistant', 'content': key}],
            )
        )

    async def execute(statement):
        async with engine.begin() as connection:
            return await connection.execute(statement)

    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql('PRAGMA foreign_keys=ON')
            await connection.run_sync(schema.create_all)
            await connection.execute(users.insert().values(uuid=OWNER.account_uuid))
            await connection.execute(workspaces.insert().values(uuid=OWNER.workspace_uuid))
            await connection.execute(conversations.insert(), [dict(**owner, uuid=key) for key in DIALOGS])
            await connection.execute(turns.insert(), rows)
        yield AssistantRecords(SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=execute)))
    finally:
        await engine.dispose()


feedback = st.tuples(
    st.integers(0, 3),
    st.sampled_from(['up', 'down', None]),
    st.text(alphabet=' ab中🚚"\t\n', max_size=20),
)


@pytest.mark.contract('semantic_dialog_feedback')
@semantic_examples
@given(edits=st.lists(feedback, min_size=2, max_size=10))
@example(
    edits=[
        (0, 'up', 'ok'),
        (1, 'down', 'late'),
        (0, 'down', ' edit '),
        (2, 'up', ''),
        (0, None, 'ignore'),
        (0, None, ''),
    ]
)
async def test_editing_one_rating_preserves_the_other_turns_and_dialogs(edits):
    ids = ['third', 'first', 'fourth', 'second']
    expected = {dialog: {} for dialog in DIALOGS}
    async with _history(ids, [0, 0, 1, 1]) as records:
        for index, rating, note in edits:
            dialog, turn = DIALOGS[index % 2], ids[index]
            await records.give_feedback(OWNER, dialog, turn, rating, note)
            if rating is None:
                expected[dialog].pop(turn, None)
            else:
                expected[dialog][turn] = {'rating': rating, 'note': note.strip() or None}
            for key in DIALOGS:
                assert await records.feedback_for(OWNER, key) == expected[key]

        exported = (await records.export(OWNER))['records']
        assert sorted(row['uuid'] for row in exported) == sorted(ids)
        for row in exported:
            saved = expected[row['conversation_uuid']].get(row['uuid'], {})
            assert row['feedback'] == saved.get('rating')
            assert row['feedback_note'] == saved.get('note')
            assert (row['feedback_at'] is not None) == bool(saved)


@pytest.mark.contract('semantic_dialog_pagination')
@semantic_examples
@given(
    seconds=st.lists(st.integers(0, 5), min_size=3, max_size=14),
    start=st.integers(0, 4),
    span=st.integers(1, 6),
    offset=st.sampled_from([-420, 0, 330, 480]),
    sizes=st.lists(st.integers(1, 5), min_size=1, max_size=4),
)
@example(seconds=[1, 1, 1, 1, 1, 2, 2, 0], start=1, span=1, offset=330, sizes=[2, 1])
async def test_export_preserves_every_turn_once_when_page_size_changes(seconds, start, span, offset, sizes):
    ids = [f'turn-{n:02}' for n in reversed(range(len(seconds)))]
    expected = [key for t, key in sorted(zip(seconds, ids, strict=True)) if start <= t < start + span]
    zone = timezone(timedelta(minutes=offset))
    since = (START.replace(tzinfo=timezone.utc) + timedelta(seconds=start)).astimezone(zone)
    until = since + timedelta(seconds=span)
    cursor = None
    seen = []
    async with _history(ids, seconds) as records:
        for page_number in range(len(ids) + 1):
            limit = sizes[page_number % len(sizes)]
            page = await records.export(OWNER, since=since, until=until, after=cursor, limit=limit)
            chunk = expected[len(seen) : len(seen) + limit]
            assert [row['uuid'] for row in page['records']] == chunk
            assert [row['messages'][0]['content'] for row in page['records']] == chunk
            seen.extend(chunk)
            cursor = page['next']
            assert bool(cursor) == (len(seen) < len(expected))
            if not cursor:
                break
    assert seen == expected
