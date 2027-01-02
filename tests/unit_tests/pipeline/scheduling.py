"""Small real controller stack with an in-process destination instead of a model."""

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.core.entities import LifecycleControlScope
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.message_policy.manager import MessagePolicyManager
from langbot.pkg.pipeline.controller import Controller
from langbot.pkg.pipeline.pool import QueryPool
from langbot.pkg.platform.logger import EventLogger
from langbot.pkg.platform.sources.web_page_bot_adapter import WebPageBotAdapter
from langbot.pkg.provider.session.sessionmgr import SessionManager
from langbot.pkg.workspace.errors import WorkspaceGenerationMismatchError
from tests.factories import friend_message_event, group_message_event, mention_chain, text_chain


SCOPE = ExecutionContext('instance', 'workspace', 1, bot_uuid='bot', pipeline_uuid='chat')


def message(text='hello', *, group=False, mention=False, sender=7):
    chain = mention_chain(text, 42) if mention else text_chain(text)
    event = group_message_event(chain, sender, group_id=10) if group else friend_message_event(chain, sender)
    return dict(
        bot_uuid='bot',
        launcher_type=LauncherTypes.GROUP if group else LauncherTypes.PERSON,
        launcher_id=10 if group else sender,
        sender_id=sender,
        message_event=event,
        message_chain=chain,
        adapter=WebPageBotAdapter(config={}, logger=EventLogger('chat', None, SCOPE, 'bot'), bot_account_id='42'),
        pipeline_uuid='chat',
        execution_context=SCOPE,
    )


async def enqueue(app, *args, **kwargs):
    query = await app.query_pool.add_query(**message(*args, **kwargs))
    object.__setattr__(query, '_completion_event', asyncio.Event())
    return query


def make_app(*, session=1, pipeline=1):
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={'concurrency': {'session': session, 'pipeline': pipeline}}),
        event_loop=asyncio.get_running_loop(),
        persistence_mgr=None,
        logger=logging.getLogger(__name__),
        query_pool=QueryPool(),
        delivered=[],
        placement=SCOPE,
    )

    async def binding(workspace, *, expected_generation):
        if (workspace, expected_generation) != (app.placement.workspace_uuid, app.placement.placement_generation):
            raise WorkspaceGenerationMismatchError('stale generation')
        return app.placement

    async def deliver(query):
        app.delivered.append(query)

    async def lookup(context, pipeline_uuid):
        if context.workspace_uuid == 'workspace' and pipeline_uuid == 'chat':
            return app.pipeline

    app.pipeline = SimpleNamespace(
        pipeline_entity=SimpleNamespace(config={'ai': {'runner': {'id': 'plugin:test/runner/default'}}}),
        bound_plugins=['test/runner'],
        bound_mcp_servers=[],
        run=deliver,
    )
    app.pipeline_mgr = SimpleNamespace(get_pipeline_by_uuid=lookup)
    app.workspace_service = SimpleNamespace(get_execution_binding=binding)
    app.sess_mgr = SessionManager(app)
    app.message_policy_mgr = MessagePolicyManager(app)
    app.task_mgr = AsyncTaskManager(app)
    return app


@asynccontextmanager
async def consuming(app, controller=None):
    consumer = asyncio.create_task((controller or Controller(app)).consumer())
    try:
        async with asyncio.timeout(4):
            yield
    finally:
        consumer.cancel()
        app.task_mgr.cancel_by_scope(LifecycleControlScope.PLATFORM)
        await asyncio.gather(consumer, return_exceptions=True)
        await app.task_mgr.wait_all()
