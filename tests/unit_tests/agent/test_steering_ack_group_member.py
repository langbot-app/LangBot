"""Steering acknowledgement for per-member group sessions."""

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.event_log_store import EventLogStore
from langbot.pkg.entity.persistence.base import Base

RUN_ID = 'run-1'
DELIVERY_ID = 'delivery-1'
WORKSPACE_ID = 'ws-1'
GROUP_ID = 'C9C42791'
MEMBER_CONVERSATION = f'groupmember_{len(GROUP_ID)}_{GROUP_ID}_A10E4D83'


@pytest.fixture
async def store(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "ack.sqlite"}')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield EventLogStore(engine)
    finally:
        await engine.dispose()


async def _claimed_source(store: EventLogStore, conversation_id: str, *, delivery_run_id: str = RUN_ID) -> None:
    # The run journal stores per-member group input under the shared group ledger id.
    await store.append_event(
        event_id='host:source',
        event_type='message.received',
        source='host_adapter',
        workspace_id=WORKSPACE_ID,
        conversation_id=conversation_id,
        run_id=RUN_ID,
        metadata={
            'steering': {
                'status': 'claimed',
                'delivery_id': DELIVERY_ID,
                'delivery_run_id': delivery_run_id,
                'lease_expires_at': 0,
            }
        },
    )


@pytest.mark.asyncio
async def test_member_scoped_run_acknowledges_group_ledger_row(store):
    await _claimed_source(store, f'group_{GROUP_ID}')

    acknowledged = await store.acknowledge_steering_deliveries(
        [DELIVERY_ID], run_id=RUN_ID, conversation_id=MEMBER_CONVERSATION, workspace_id=WORKSPACE_ID
    )

    assert acknowledged == [DELIVERY_ID]
    source = await store.get_event('host:source')
    assert source['metadata']['steering']['status'] == 'acknowledged'


@pytest.mark.asyncio
async def test_plain_conversation_still_acknowledges(store):
    await _claimed_source(store, 'person_42')

    assert await store.acknowledge_steering_deliveries(
        [DELIVERY_ID], run_id=RUN_ID, conversation_id='person_42', workspace_id=WORKSPACE_ID
    ) == [DELIVERY_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('row_conversation', 'run_id'),
    [('group_OTHER', RUN_ID), (f'group_{GROUP_ID}', 'another-run')],
)
async def test_other_group_or_run_is_not_acknowledged(store, row_conversation, run_id):
    await _claimed_source(store, row_conversation)

    assert (
        await store.acknowledge_steering_deliveries(
            [DELIVERY_ID], run_id=run_id, conversation_id=MEMBER_CONVERSATION, workspace_id=WORKSPACE_ID
        )
        == []
    )
