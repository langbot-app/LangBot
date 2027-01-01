"""Exercise commands with a durable transcript and inspect the request at the Runner boundary."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.agent.runner.query_entry_adapter import QueryEntryAdapter
from langbot.pkg.agent.runner.transcript_store import TranscriptStore
from langbot.pkg.command.builtin import execute_builtin
from langbot.pkg.message_policy.manager import MessagePolicyManager
from langbot.pkg.pipeline.pool import QueryPool
from tests.unit_tests.agent.test_orchestrator_integration import TEST_CONTEXT, FakeRegistry, make_descriptor, make_query


class Chat:
    def __init__(self, db):
        query = make_query()
        pipeline = SimpleNamespace(pipeline_entity=SimpleNamespace(config=query.pipeline_config), bound_plugins=[])
        self.bot_id = query.bot_uuid
        self.store = TranscriptStore(db.get_db_engine())
        self.pool = QueryPool(max_queries=1, max_queries_per_workspace=1)
        ap = SimpleNamespace(
            pipeline_mgr=SimpleNamespace(get_pipeline_by_uuid=AsyncMock(return_value=pipeline)),
            sess_mgr=SimpleNamespace(get_session=AsyncMock(side_effect=lambda q: q.session)),
            runner_registry=FakeRegistry(make_descriptor()),
            persistence_mgr=db,
            query_pool=self.pool,
        )
        ap.message_policy_mgr = MessagePolicyManager(ap)
        self.bot = SimpleNamespace(
            ap=ap, execution_context=TEST_CONTEXT, bot_entity=SimpleNamespace(command_settings={})
        )
        self.event = SimpleNamespace(
            _selected_route={'id': 'chat', 'target_type': 'pipeline', 'target_uuid': query.pipeline_uuid}
        )

    async def answer(self, user, question, reply):
        for role, text in [('user', question), ('assistant', reply)]:
            await self.store.append_transcript(
                None, role, f'person_{user}', role, self.bot_id, TEST_CONTEXT.workspace_uuid, text
            )

    async def command(self, user, name):
        query = make_query()
        query.launcher_id = query.sender_id = query.message_event.sender.id = user
        query.session.using_conversation = None
        query.workspace_uuid = TEST_CONTEXT.workspace_uuid
        return await execute_builtin(self.bot, self.event, None, name, name, query, query.session, False)

    async def take_request(self, user, *, retry=True):
        (queued,) = self.pool.queries
        if retry:
            assert queued.variables['_standalone_turn']
        assert queued.pipeline_uuid == self.event._selected_route['target_uuid']
        envelope = QueryEntryAdapter.query_to_event(queued)
        assert (envelope.conversation_id, envelope.actor.actor_id) == (f'person_{user}', user)
        assert (envelope.bot_id, envelope.workspace_id) == (self.bot_id, TEST_CONTEXT.workspace_uuid)
        assert await self.pool.remove_query(queued)
        return envelope.input

    async def messages(self, user):
        rows = await self.store.get_legacy_provider_messages(
            f'person_{user}', bot_id=self.bot_id, workspace_id=TEST_CONTEXT.workspace_uuid, strict_thread=True
        )
        return [(row.role, row.content) for row in rows]
