"""Observe activity messages at the platform boundary of real, scoped chat turns."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from langbot_plugin.api.entities.builtin.platform.message import At

from langbot.libs.wecom_ai_bot_api.wecombotevent import WecomBotEvent
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
from langbot.pkg.i18n import language_scope, t
from langbot.pkg.i18n.workspace import set_workspace_language
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.pipeline.activity import notify_activity
from langbot.pkg.platform.adapters.wecombot.adapter import WecomBotAdapter
from langbot.pkg.provider.tools.toolmgr import ToolManager
from langbot.pkg.workspace.service import WorkspaceService
from tests.factories import text_chain
from unit_tests.pipeline.scheduling import SCOPE, make_app, message


@pytest.fixture
async def app(tmp_path):
    app = make_app()
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "languages.db"}')
    db = app.persistence_mgr = PersistenceManager(app)
    db.db = SimpleNamespace(get_engine=lambda: engine)
    app.workspace_service = WorkspaceService(app, instance_uuid='instance')
    try:
        async with engine.begin() as con:
            for model in (Workspace, WorkspaceExecutionState, WorkspaceMetadata):
                await con.run_sync(model.__table__.create)
            for key in ('workspace', 'second'):
                await con.execute(
                    sa.insert(Workspace).values(
                        uuid=key, name=key, slug=key, instance_uuid='instance', source='cloud_projection'
                    )
                )
                await con.execute(
                    sa.insert(WorkspaceExecutionState).values(
                        workspace_uuid=key, instance_uuid='instance', source='cloud'
                    )
                )
        writer = SimpleNamespace(persistence_mgr=db)
        await set_workspace_language(writer, 'workspace', 'zh_Hans')
        await set_workspace_language(writer, 'second', 'en_US')
        yield app
    finally:
        await engine.dispose()


async def turn(app, *, config=None, group=False, scope=SCOPE, quote=False, mention=False):
    fields = message(group=group)
    fields['execution_context'] = scope
    query = await app.query_pool.add_query(**fields)
    policy = MessagePolicyRuntime(app, {'output': {'misc': {'quote-origin': quote, 'at-sender': mention}}})
    policy.attach(query, {'output': {'misc': {'activity-enabled': True, **(config or {})}}})
    delivered = []

    async def send(source, chain, quoted):
        delivered.append((source, chain, quoted))

    async def no_stream():
        return False

    target = SimpleNamespace(is_stream_output_supported=no_stream, reply_message=send)
    query.adapter.set_ws_adapter(target)
    return query, delivered, target


def texts(delivered):
    return [str(chain) for _, chain, _ in delivered]


async def test_concurrent_workspaces_use_their_own_language_and_restore_the_callers(app):
    first, zh, _ = await turn(app)
    second, en, _ = await turn(app, scope=replace(SCOPE, workspace_uuid='second'))
    with language_scope('en_US'):
        await asyncio.gather(
            notify_activity(app, first, 'tool', 'search'), notify_activity(app, second, 'tool', 'search')
        )
        assert t('Agent is calling tool: {tools}', tools='x') == 'Agent is calling tool: x'
    assert texts(zh) == ['🛠️ Agent 正在调用工具：search']
    assert texts(en) == ['🛠️ Agent is calling tool: search']


async def test_group_notice_quotes_the_incoming_message_and_mentions_its_sender(app):
    query, delivered, _ = await turn(app, group=True, quote=True, mention=True)
    await notify_activity(app, query, 'knowledge', 'docs')
    [(source, chain, quoted)] = delivered
    assert source is query.message_event and quoted
    assert isinstance(chain[0], At) and str(chain[0].target) == str(query.sender_id)
    assert '正在查询知识库：docs' in str(chain)


@pytest.mark.parametrize(
    'category,allowed', [('knowledge', 'Custom search {literal}'), ('tool', 'Find docs {literal}')]
)
async def test_category_switches_and_literal_template_text(app, category, allowed):
    query, delivered, _ = await turn(
        app,
        config={
            f'activity-{category}': False,
            'tool-call-hint': 'Custom {tools} {literal}',
            'knowledge-retrieval-hint': 'Find {name} {literal}',
        },
    )
    await notify_activity(app, query, 'tool', 'search')
    await notify_activity(app, query, 'knowledge', 'docs')
    assert texts(delivered) == [allowed]


async def test_source_names_require_opt_in_and_use_the_workspace_label(app):
    hidden, private, _ = await turn(app)
    visible, public, _ = await turn(app, config={'activity-show-source': True})
    labels = {'plugin': '插件', 'mcp': 'MCP', 'native': '内置', 'skill': '技能', 'platform': '平台'}
    for query in (hidden, visible):
        for source in labels:
            await notify_activity(app, query, 'tool', 'search', source=source, source_name='Example')
    prefix = '🛠️ Agent 正在调用工具：search'
    assert texts(private) == [prefix] * len(labels)
    assert texts(public) == [f'{prefix} · {label}: Example' for label in labels.values()]


@pytest.mark.parametrize('source,action', [('plugin', 'query'), ('plugin', 'list'), ('mcp', 'list')])
async def test_tool_calls_keep_nested_search_notices_and_the_monitoring_result(app, source, action):
    query, delivered, _ = await turn(app)
    events = []

    async def record(context, **event):
        events.append(
            (context.workspace_uuid, event['tool_name'], event['tool_source'], event['status'], event['result'])
        )

    async def available(*args, **kwargs):
        return True

    async def invoke(name, parameters, query, *, source_id):
        if parameters['action'] == 'query':
            await notify_activity(app, query, 'knowledge', 'docs')
        return 'found'

    app.monitoring_service = SimpleNamespace(record_tool_call=record)
    manager = ToolManager(app)
    manager.plugin_tool_loader = manager.mcp_tool_loader = SimpleNamespace(has_tool=available, invoke_tool=invoke)
    result = await manager.execute_func_call(
        'lookup_docs', {'action': action}, query, source_ref={'source': source, 'source_id': 'example/Docs'}
    )
    assert result == 'found'
    assert events == [('workspace', 'lookup_docs', source, 'success', 'found')]
    expected = ['🛠️ Agent 正在调用工具：lookup_docs']
    if action == 'query':
        expected.append('🔍 Agent 正在查询知识库：docs')
    assert texts(delivered) == expected


async def test_wecom_progress_stays_open_after_a_final_notice(app):
    query, _, _ = await turn(app)
    chunks = []

    async def send(key, content, *, is_final):
        chunks.append((key, content, is_final))
        return True

    query.adapter = WecomBotAdapter.model_construct(config={}, bot=SimpleNamespace(push_stream_chunk=send))
    query.message_event.source_platform_object = WecomBotEvent({'msgid': 'inbound'})
    policy = await app.message_policy_mgr.for_query(query)
    query.resp_messages = [SimpleNamespace(is_final=False)]
    await policy.send_notice(query, text_chain('stopped'), is_final=True)
    query.resp_messages[-1].is_final = True
    await notify_activity(app, query, 'tool', 'search')
    assert chunks == [('inbound', 'stopped', True), ('inbound', '🛠️ Agent 正在调用工具：search', False)]


async def test_stale_placement_and_messages_without_opt_in_are_silent(app):
    query, delivered, _ = await turn(app)
    active = query.pipeline_config
    for config in (
        None,
        {},
        {'output': None},
        {'output': {'misc': None}},
        {'output': {'misc': {'activity-enabled': False}}},
    ):
        query.pipeline_config = config
        await notify_activity(app, query, 'tool', 'search')
    query.pipeline_config = active
    await app.persistence_mgr.execute_async(
        sa.update(WorkspaceExecutionState)
        .where(WorkspaceExecutionState.workspace_uuid == 'workspace')
        .values(active_generation=2)
    )
    await notify_activity(app, query, 'tool', 'search')
    assert delivered == []
    current, output, _ = await turn(app, scope=replace(SCOPE, placement_generation=2))
    await notify_activity(app, current, 'tool', 'search')
    assert texts(output) == ['🛠️ Agent 正在调用工具：search']


async def test_concurrent_operations_do_not_overlap_or_deduplicate():
    # Hold the destination open without database latency serializing the sends.
    app = make_app()
    query, delivered, target = await turn(
        app, config={'knowledge-retrieval-hint': 'Find {name}', 'tool-call-hint': 'Run {tools}'}
    )
    send = target.reply_message
    started, release = asyncio.Event(), asyncio.Event()
    active = 0
    peak = 0

    async def blocked(*args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        started.set()
        await release.wait()
        await send(*args)
        active -= 1

    target.reply_message = blocked
    first = asyncio.create_task(notify_activity(app, query, 'knowledge', 'docs'))
    try:
        await asyncio.wait_for(started.wait(), 2)
        rest = [
            asyncio.create_task(notify_activity(app, query, *op)) for op in [('tool', 'search'), ('knowledge', 'docs')]
        ]
        await asyncio.sleep(0)
    finally:
        release.set()
    await asyncio.gather(first, *rest)
    assert peak == 1
    assert texts(delivered) == ['Find docs', 'Run search', 'Find docs']


@pytest.mark.parametrize('failure', ['offline', 'cancel', 'timeout'])
async def test_delivery_failure_does_not_block_the_next_notice(app, failure, monkeypatch):
    query, delivered, target = await turn(app)
    send = target.reply_message

    attempted = False

    async def fail(*args):
        nonlocal attempted
        attempted = True
        if failure == 'offline':
            raise RuntimeError('offline')
        if failure == 'cancel':
            raise asyncio.CancelledError
        # Advance the clock only while the transport is stalled. The production
        # timeout still has to cancel the send and release this conversation.
        loop = asyncio.get_running_loop()
        now = loop.time
        with monkeypatch.context() as clock:
            clock.setattr(loop, 'time', lambda: now() + 4)
            await asyncio.Event().wait()

    target.reply_message = fail
    async with asyncio.timeout(10):
        if failure == 'cancel':
            with pytest.raises(asyncio.CancelledError):
                await notify_activity(app, query, 'knowledge', 'docs')
        else:
            await notify_activity(app, query, 'knowledge', 'docs')
        assert attempted
        target.reply_message = send
        await notify_activity(app, query, 'tool', 'search')
    assert texts(delivered) == ['🛠️ Agent 正在调用工具：search']


def test_activity_config_stays_in_chat_when_splitting_bot_policy():
    from langbot.pkg.message_policy.schema import split_legacy_config

    original = {
        'output': {
            'misc': {
                'activity-enabled': True,
                'activity-tool': False,
                'activity-knowledge': True,
                'activity-show-source': True,
                'knowledge-retrieval-hint': 'Find {name}',
                'quote-origin': True,
            }
        }
    }
    chat, policy = split_legacy_config(original)
    assert chat['output']['misc']['activity-enabled'] is True
    assert chat['output']['misc']['activity-tool'] is False
    assert chat['output']['misc']['knowledge-retrieval-hint'] == 'Find {name}'
    assert 'activity-enabled' not in policy['output']['misc']
    assert policy['output']['misc']['quote-origin'] is True
