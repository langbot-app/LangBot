"""Bot command dispatch through the real policy, command manager and run ledger."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot_plugin.api.definition.abstract.platform.adapter import AbstractMessagePlatformAdapter
from langbot_plugin.api.entities.builtin.command.context import CommandReturn
from langbot_plugin.api.entities.builtin.platform.events import MemberJoinedEvent, MessageReceivedEvent
import langbot_plugin.api.entities.builtin.platform.message as pm
from langbot_plugin.api.entities.context import EventContext

from langbot.pkg.command.cmdmgr import CommandManager
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from langbot.pkg.entity.persistence.bot import BotAdmin
from langbot.pkg.entity.persistence.execution_lease import ExecutionLeaseScope
from langbot.pkg.entity.persistence.runner_state import RunnerState
from langbot.pkg.message_policy.runtime import FilterVerdict, MessagePolicyRuntime
from langbot.pkg.message_policy.schema import neutral_policy
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.pipeline.pool import QueryPool
from langbot.pkg.platform.botmgr import RuntimeBot
from langbot.pkg.platform.logger import EventLogger
from langbot.pkg.provider.session.sessionmgr import SessionManager


def make_message_event(text: str, chat_type='private', chat_id='1001', *, sender_id=None):
    chain = pm.MessageChain([pm.Plain(text=text)])
    sender = {'id': sender_id if sender_id is not None else chat_id, 'nickname': 'User'}
    ev = MessageReceivedEvent(
        instance_uuid='inst-1',
        workspace_uuid='ws-1',
        placement_generation=1,
        bot_uuid='bot-123',
        adapter_name='aiocqhttp',
        source_platform_object={'raw': True},
        message_chain=chain,
        sender=sender,
        chat_type=chat_type,
        chat_id=chat_id,
    )
    return ev


class FakeCommandManifest:
    def __init__(self, owner: str, name: str, config=None):
        self.spec = {'config': config} if config is not None else None
        self.owner = owner
        self.metadata = SimpleNamespace(name=name)


def _runtime(command_settings, plugin_processors):
    context = ExecutionContext('inst-1', 'ws-1', 1)
    entity = SimpleNamespace(
        workspace_uuid='ws-1',
        uuid='bot-123',
        name='TestBot',
        adapter='aiocqhttp',
        enable=True,
        event_bindings=[],
        plugin_processors=plugin_processors or [],
        command_settings=command_settings or {'enabled': True, 'prefixes': ['/'], 'processors': []},
    )
    ap = SimpleNamespace(
        logger=logging.getLogger(__name__),
        query_pool=QueryPool(),
        instance_config=SimpleNamespace(data={'concurrency': {'session': 1}}),
    )
    ap.cmd_mgr = CommandManager(ap)
    ap.cmd_mgr.cmd_list = []
    ap.sess_mgr = SessionManager(ap)
    bot = RuntimeBot(ap, entity, None, EventLogger(entity.name, ap, context, entity.uuid), context)
    bot.command_processor_configs = {}

    async def get_agent(_context, processor_uuid):
        if not processor_uuid.startswith('proc-'):
            return None
        name = processor_uuid[len('proc-') :]
        return {
            'uuid': processor_uuid,
            'kind': 'command_processor',
            'component_ref': f'plugin:author/{name}',
            'config': {'command_config': bot.command_processor_configs.get(name, {})},
        }

    ap.agent_service = SimpleNamespace(get_agent=get_agent)
    return bot


def make_bot(command_settings=None, plugin_processors=None):
    """Configurable plugin and trace boundaries shared with preview and session contract suites."""
    bot = _runtime(command_settings, plugin_processors)
    bot.ap.plugin_connector = SimpleNamespace(list_commands=AsyncMock(return_value=[]))
    bot.ap.cmd_mgr.is_admin = AsyncMock(return_value=False)
    bot._record_event_route_trace = AsyncMock(wraps=bot._record_event_route_trace)
    bot.logger.warning = AsyncMock(wraps=bot.logger.warning)
    return bot


class Chat:
    """The platform, plugin runtime and independent subscription endpoints seen by a bot."""

    def __init__(self):
        self.commands = [FakeCommandManifest('author/art', 'draw'), FakeCommandManifest('author/other', 'draw')]
        self.hooks = []
        self.live_queries = []
        self.prevent = None
        self.requests = []
        self.output = CommandReturn(text='done')
        self.replies = []
        self.fail_delivery = False
        self.primary = []
        self.subscriptions = []
        self.ingress = {}
        self.messages = []

    async def reply_message(self, *, message_source, message, quote_origin):
        if self.fail_delivery:
            raise RuntimeError('send failed')
        self.replies.append(message)

    async def is_stream_output_supported(self):
        return False

    async def list_commands(self, plugins):
        return [cmd for cmd in self.commands if plugins is None or cmd.owner in plugins]

    async def require_workspace_context(self, context):
        return context

    async def execute_command(self, ctx, bound_plugins):
        self.requests.append((ctx, bound_plugins))
        yield self.output

    async def emit_event(self, event, plugins):
        self.hooks.append((event, plugins))
        query = getattr(event, 'query', None)
        if query is not None:
            active = await self.bot.ap.query_pool.get_query_by_legacy_id('ws-1', query.query_id)
            self.live_queries.append(active)
        ctx = EventContext.from_event(event)
        if event.event_name == self.prevent:
            ctx.prevent_default()
        return ctx

    async def process(self, event, adapter, **kwargs):
        self.primary.append(event)

    async def subscribed(self, event, adapter, processor_uuid, execution_id):
        self.subscriptions.append(processor_uuid)

    async def record_message(self, context, **data):
        self.messages.append(data)
        return 'message'

    async def record_ingress_event(self, context, *, event_id, **data):
        self.ingress[event_id] = data

    async def send(self, event):
        await self.bot._handle_platform_event_body(event, self.bot.adapter, execution_id='request')
        assert not self.bot.ap.query_pool.cached_queries
        return self.ingress['request']


@pytest.fixture
async def chat():
    endpoint = Chat()
    settings = {'prefixes': ['!', '!!', '/'], 'processors': [{'processor_uuid': 'proc-art'}]}
    bot = endpoint.bot = _runtime(settings, [{'processor_uuid': 'subscriber'}])
    bot.adapter = Mock(
        spec=AbstractMessagePlatformAdapter,
        reply_message=endpoint.reply_message,
        is_stream_output_supported=endpoint.is_stream_output_supported,
    )
    bot._dispatch_eba_event_to_processor = endpoint.process
    bot._dispatch_plugin_subscription = endpoint.subscribed
    ap = bot.ap
    ap.plugin_connector = ap.monitoring_service = endpoint
    endpoint.policy = MessagePolicyRuntime(ap, neutral_policy())

    async def bind(query):
        endpoint.policy.attach(query)

    ap.message_policy_mgr = SimpleNamespace(bind_query=bind)
    engine = create_async_engine('sqlite+aiosqlite://')
    ap.persistence_mgr = PersistenceManager(ap)
    ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    endpoint.ledger = RunLedgerStore(engine)
    try:
        async with engine.begin() as conn:
            for table in (BotAdmin, RunnerState, AgentRun, AgentRunEvent, ExecutionLeaseScope):
                await conn.run_sync(table.__table__.create)
            for workspace, bot_id, user in [
                ('ws-1', 'bot-123', 'owner'),
                ('ws-2', 'bot-123', 'guest'),
                ('ws-1', 'other', 'guest'),
            ]:
                await conn.execute(
                    sa.insert(BotAdmin).values(
                        workspace_uuid=workspace, bot_uuid=bot_id, launcher_type='person', launcher_id=user
                    )
                )
        yield endpoint
    finally:
        await engine.dispose()


async def test_disabled_listener_and_command_share_entry_selection(chat):
    chat.policy = MessagePolicyRuntime(
        chat.bot.ap, {'plugins': {'enable_all': False, 'plugins': [{'author': 'author', 'name': 'enabled'}]}}
    )
    event = make_message_event('/draw')
    await chat.send(event)
    assert chat.hooks and all(plugins == ['author/enabled'] for _, plugins in chat.hooks)
    assert chat.primary == [event] and not chat.requests


async def test_onebot_recall_notifies_selected_plugins_without_consuming_event(chat):
    from langbot.pkg.platform.adapters.aiocqhttp.event_converter import AiocqhttpEventConverter

    chat.bot.bot_entity.message_policy = {
        'plugins': {'enable_all': False, 'plugins': [{'author': 'author', 'name': 'audit'}]}
    }
    event = AiocqhttpEventConverter.notice_to_eba(
        SimpleNamespace(notice_type='friend_recall', message_id=23, user_id=1)
    )
    await chat.send(event)
    ((hook, plugins),) = chat.hooks
    assert (hook.event_name, hook.message_id, plugins) == ('MessageDeleted', 23, ['author/audit'])
    assert chat.primary == [event]


@pytest.mark.parametrize('name', ['status', 'draw'])
@pytest.mark.parametrize(
    'kind, mode', [('private', 'silent'), ('private', 'notice'), ('group', 'silent'), ('group', 'notice')]
)
async def test_denial_is_terminal_but_keeps_subscriptions(chat, name, kind, mode):
    settings = chat.bot.bot_entity.command_settings
    settings.update(denied_reply=mode, plugin_permissions={'author/art/draw': 'admins'})
    # The group ID belongs to an admin, the sender only administers other bots or workspaces.
    event = make_message_event('/' + name, kind, 'owner' if kind == 'group' else 'guest', sender_id='guest')
    outcome = await chat.send(event)
    assert not chat.primary and not chat.requests
    assert chat.subscriptions == ['subscriber']
    assert [str(m) for m in chat.replies] == (['Permission denied'] if mode == 'notice' else [])
    assert outcome['status'] == 'completed'
    (denied,) = [route for route in outcome['routes'] if isinstance(route, dict)]
    assert denied['status'] == 'denied' and denied['failure_code'] == 'command_permission_denied'
    assert denied['denied_reply'] == mode
    assert denied['command_kind'] == ('builtin' if name == 'status' else 'plugin')


@pytest.mark.parametrize(
    'kind,actor,permission,privilege',
    [
        ('private', 123456, 'everyone', 1),
        ('private', 'owner', 'admins', 2),
        ('group', 'owner', 'admins', 2),
        ('group', 'guest', 'everyone', 1),
    ],
)
async def test_command_reaches_one_owner_with_the_actual_actor_and_session(chat, kind, actor, permission, privilege):
    chat.bot.bot_entity.command_settings.update(plugin_permissions={'author/art/draw': permission})
    group = kind == 'group'
    target = 'team' if group else actor
    event = make_message_event('!!draw cat', kind, target, sender_id=actor)
    event.message_chain = pm.MessageChain([pm.At(target='bot-account'), pm.Plain(text=' !!draw cat')])
    outcome = await chat.send(event)
    assert not chat.primary and not chat.subscriptions
    assert [str(m) for m in chat.replies] == ['done']
    ((ctx, owners),) = chat.requests
    assert owners == ['author/art'] and ctx.privilege == privilege
    assert ctx.session.launcher_id == target and type(ctx.session.launcher_id) is type(target)
    assert ctx.command_text == 'draw cat' and ctx.full_command_text == '!!draw cat'
    hooks = {hook.event_name: hook for hook, _ in chat.hooks}
    expected = 'Group' if group else 'Person'
    assert {'MessageReceived', expected + 'MessageReceived', expected + 'CommandSent'} == set(hooks)
    command = hooks[expected + 'CommandSent']
    assert command.sender_id == actor and command.is_admin is (privilege == 2)
    assert {hook.query.query_uuid for hook in hooks.values()} == {ctx.query_uuid}
    assert len(chat.live_queries) == len(chat.hooks)
    assert all(q is command.query and q.bot_uuid == 'bot-123' for q in chat.live_queries)
    assert outcome['status'] == 'completed'


@pytest.mark.parametrize('prevent', ['PersonMessageReceived', 'PersonCommandSent'])
async def test_prevented_plugin_command_is_consumed_before_execution(chat, prevent):
    chat.prevent = prevent
    outcome = await chat.send(make_message_event('/draw cat'))
    assert not chat.requests and not chat.primary and not chat.replies
    (trace,) = outcome['routes']
    assert trace['target_type'] == 'plugin' and trace['status'] == 'delivered'
    assert trace['hook'] == ('CommandSent' if prevent == 'PersonCommandSent' else 'MessageReceived')


@pytest.mark.parametrize('error', [None, 'plugin failed'])
async def test_command_result_matches_delivery_and_durable_history(chat, error):
    chat.output = (
        CommandReturn(error=error)
        if error
        else CommandReturn(text='done', file_url='https://example.invalid/art', file_name='cat.png')
    )
    outcome = await chat.send(make_message_event('/draw cat'))
    (trace,) = outcome['routes']
    assert trace['status'] == ('failed' if error else 'delivered')
    assert outcome['status'] == ('failed' if error else 'completed')
    assert trace['target_type'] == 'plugin_command' and trace['target_uuid'] == 'author/art/draw'
    logs, _ = await chat.bot.logger.get_logs(-1, 50)
    assert any(
        e.metadata and e.metadata.get('target_uuid') == 'author/art/draw' and e.metadata.get('status') == 'matched'
        for e in logs
    )
    run = await chat.ledger.get_run(trace['run_id'], workspace_uuid='ws-1')
    assert run and run['status'] == ('failed' if error else 'completed')
    assert run['status_reason'] == error
    assert [message['run_id'] for message in chat.messages] == [run['run_id']]
    assert (run['bot_id'], run['binding_id'], run['runner_id']) == (
        'bot-123',
        'command_processor:proc-art',
        'plugin:author/art',
    )
    assert run['metadata']['source'] == 'platform' and run['metadata']['command'] == 'draw'
    assert run['metadata']['input_event']['text'] == '/draw cat'
    events, *_ = await chat.ledger.page_run_events(run_id=run['run_id'])
    (output,) = [e['data'] for e in events if e['type'] == 'command.output']
    (reply,) = chat.replies
    if error:
        assert output == {'error': error} and str(reply) == error
    else:
        assert output == {'text': 'done', 'file_url': 'https://example.invalid/art', 'file_name': 'cat.png'}
        assert reply[0].text == 'done' and reply[1].name == 'cat.png' and reply[1].url == output['file_url']


@pytest.mark.parametrize('fails', [False, True])
async def test_builtin_terminal_route_survives_ingress(chat, fails):
    chat.fail_delivery = fails
    event = make_message_event('/version', chat_id='owner')
    object.__setattr__(event, '_selected_route', {'id': 'chat'})
    result = await chat.bot._try_handle_plugin_command(event, chat)
    assert result['target_type'] == 'builtin_command'
    assert result['route_ref'] == 'builtin:version' and result['binding_id'] == 'chat'
    assert result['status'] == ('failed' if fails else 'delivered')
    assert bool(chat.replies) is not fails


@pytest.mark.parametrize(
    'text,builtin,enabled,expected',
    [
        ('/new', True, True, ('', 'new')),
        ('/reset', True, True, ('', 'new')),
        ('/new', False, True, ('author/example', 'new')),
        ('/new', True, False, None),
    ],
)
async def test_system_command_resolution(text, builtin, enabled, expected):
    bot = make_bot(
        {'enabled': enabled, 'builtin': {'new': {'enabled': builtin}}, 'processors': [{'plugin_id': 'author/example'}]}
    )
    bot.ap.plugin_connector.list_commands.return_value = [FakeCommandManifest('author/example', 'new')]
    match = await bot._match_plugin_command(make_message_event(text))
    assert (match[:2] if match else None) == expected


async def test_unknown_disabled_and_unbound_inputs_do_not_run_commands(chat):
    bot = chat.bot
    assert await bot._match_plugin_command(MemberJoinedEvent()) is None
    assert await bot._match_plugin_command(make_message_event('/unknown arg')) is None
    for binding in [{'processor_uuid': 'proc-art', 'enabled': False}, {'processor_uuid': 'agent-1'}]:
        bot.bot_entity.command_settings['processors'] = [binding]
        assert await bot._match_plugin_command(make_message_event('/draw')) is None
    assert not chat.requests


@pytest.mark.parametrize('first', ['art', 'other'])
async def test_duplicate_names_follow_processor_order_and_plugin_selection(chat, first):
    configured = [first, 'other' if first == 'art' else 'art']
    settings = chat.bot.bot_entity.command_settings
    settings['processors'] = [{'processor_uuid': 'proc-' + name} for name in configured]
    event = make_message_event('/draw cat')
    match = await chat.bot._match_plugin_command(event)
    assert match[:2] == ('author/' + first, 'draw')
    chat.policy = MessagePolicyRuntime(
        chat.bot.ap,
        {
            'plugins': {
                'enable_all': False,
                'plugins': [{'author': 'author', 'name': name} for name in reversed(configured)],
            }
        },
    )
    await chat.send(event)
    assert [owners for ctx, owners in chat.requests] == [['author/' + configured[1]]]


@pytest.mark.parametrize('schema', [True, False])
async def test_bound_instance_overrides_defaults_and_legacy_command_needs_no_schema(chat, schema):
    if schema:
        chat.commands = [
            FakeCommandManifest(
                'author/art',
                'draw',
                [
                    {'name': 'style', 'type': 'string', 'default': 'plain'},
                    {'name': 'count', 'type': 'integer', 'default': 1},
                ],
            )
        ]
        chat.bot.command_processor_configs['art'] = {'draw': {'style': 'anime'}, 'other': {'x': 1}}
    await chat.send(make_message_event('!draw cat'))
    ((ctx, owners),) = chat.requests
    assert ctx.config == ({'style': 'anime', 'count': 1} if schema else {})
    assert ctx.command == 'draw' and owners == ['author/art']


@pytest.mark.parametrize('admitted', [True, False])
async def test_permission_notice_requires_group_admission(chat, admitted):
    chat.bot.bot_entity.command_settings.update(denied_reply='notice', group_bypass_respond_rules=admitted)
    chat.policy.policy['trigger']['group-respond-rules']['enabled'] = True
    await chat.send(make_message_event('/status', 'group', 'team', sender_id='guest'))
    assert [str(m) for m in chat.replies] == (['Permission denied'] if admitted else [])
    assert not chat.requests and not chat.primary


@pytest.mark.parametrize('reason,notice', [('rate-limit', 'Slow down!'), ('content-filter', 'Blocked by filter!')])
async def test_policy_drop_sends_user_notice(chat, reason, notice):
    async def reject(*args):
        return False

    async def block(*args):
        return FilterVerdict(allowed=False, user_notice=notice, policy_item='safety.content-filter')

    if reason == 'rate-limit':
        chat.policy.policy['safety']['rate-limit']['enabled'] = True
        chat.policy.policy['output']['misc']['rate-limit-hint'] = notice
        chat.policy.rate_limiter = SimpleNamespace(require_access=reject)
    else:
        chat.policy.filter_inbound = block
    outcome = await chat.send(make_message_event('/draw cat'))
    assert [str(m) for m in chat.replies] == [notice]
    assert not chat.requests
    (dropped,) = outcome['routes']
    assert dropped['status'] == 'discarded' and dropped['policy_item'] == reason


async def test_missing_windows_and_linux_fonts_preserve_chinese_reply(monkeypatch):
    from langbot.pkg.render import service
    from tests.factories import FakeApp

    app = FakeApp()
    runtime = MessagePolicyRuntime(
        app,
        {'output': {'long-text-processing': {'threshold': 100, 'strategy': 'image', 'font-path': '/nonexistent.ttf'}}},
        rate_limiter=SimpleNamespace(),
    )
    paths = []

    async def unavailable(*args):
        raise service.RenderError()

    def missing(renderer, path):
        paths.append(path)
        raise OSError('missing font')

    monkeypatch.setattr(service, 'connection', unavailable)
    monkeypatch.setattr(service.TextImageRenderer, 'get_font', missing)
    monkeypatch.setattr(
        service.TextImageRenderer, 'text_to_image', lambda *_args, **_kwargs: pytest.fail('no suitable font')
    )
    text = '本周排行：第一名 小明' * 12
    chain = pm.MessageChain([pm.Plain(text=text)])
    assert await runtime.process_long_text(SimpleNamespace(_execution_context=None), chain) is chain
    assert '/nonexistent.ttf' in paths
    assert any(path.endswith('msyh.ttc') for path in paths) and any('NotoSansCJK' in path for path in paths)
    with pytest.raises(service.RenderError) as error:
        await service.pictures(app, None, text, service.Card())
    assert error.value.code == 'render_unavailable'


def session_bot(kind='pipeline'):
    from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
    from langbot.pkg.agent.runner.query_bridge import QueryRunBridge
    from langbot.pkg.agent.runner.binding_resolver import AgentBindingResolver

    bot = make_bot()
    bot._resolve_eba_event_binding = Mock(return_value={'id': 'route', 'target_type': kind, 'target_uuid': 'target'})
    rid = 'plugin:author/example/default'
    descriptor = RunnerDescriptor(
        id=rid,
        source='plugin',
        plugin_author='author',
        plugin_name='example',
        runner_name='default',
        usages=['agent'],
        label={'en_US': 'Demo'},
        raw_manifest={
            'metadata': {
                'session_controls': {
                    'owners_config': 'owners',
                    'commands': {k: {'en_US': k} for k in ('resume', 'new', 'model', 'fast', 'effort')},
                }
            }
        },
    )
    cfg = {'runner': {'id': rid}, 'runner_config': {rid: {'owners': '{"bot-123":"1001"}'}}}
    ap = bot.ap
    ap.runner_registry = SimpleNamespace(
        get=AsyncMock(return_value=descriptor), list_runners=AsyncMock(return_value=[descriptor])
    )
    ap.agent_run_orchestrator = SimpleNamespace(query_bridge=QueryRunBridge(AgentBindingResolver()))
    ap.agent_service.get_agent = AsyncMock(return_value={'uuid': 'target', 'kind': 'agent', 'config': cfg})
    ap.pipeline_mgr = SimpleNamespace(
        get_pipeline_by_uuid=AsyncMock(
            return_value=SimpleNamespace(pipeline_entity=SimpleNamespace(config={'ai': cfg}))
        )
    )
    runtime = MessagePolicyRuntime(ap, neutral_policy())

    async def bind(query, config=None):
        runtime.attach(query, config)

    async def emit(event, plugins):
        return EventContext.from_event(event)

    runtime.send_command_reply = AsyncMock()
    ap.message_policy_mgr = SimpleNamespace(bind_query=bind)
    ap.plugin_connector.emit_event = emit
    return bot, runtime


@pytest.mark.parametrize('kind', ['pipeline', 'agent'])
async def test_session_commands_project_the_selected_chat_and_filter_help(monkeypatch, kind):
    from langbot.pkg.agent.runner import session_controls

    bot, policy = session_bot(kind)
    adapter = Mock(spec=AbstractMessagePlatformAdapter)
    operations = []

    async def invoke(host, context, event, binding, descriptor, operation, argument):
        operations.append((operation, argument, event.conversation_id, binding.binding_id))
        assert event.workspace_id == context.workspace_uuid == 'ws-1'
        assert event.actor.actor_id == '1001' and event.bot_id == 'bot-123'
        return SimpleNamespace(text='ok', settings={'effort': {}, 'model': {}})

    monkeypatch.setattr(session_controls, 'session_operation', invoke)

    async def command(text):
        event = make_message_event(text)
        policy.send_command_reply.reset_mock()
        query, _ = await bot._begin_message(event, adapter)
        try:
            assert await bot._try_handle_plugin_command(event, adapter)
            return str(policy.send_command_reply.await_args.args[1]) if policy.send_command_reply.await_count else ''
        finally:
            await bot.ap.query_pool.remove_query(query)

    help_text = await command('/help')
    assert '/effort' in help_text and '/model' in help_text and '/fast' not in help_text
    assert help_text.count('/new') == 1
    for text in ['/resume 2', '/effort high', '/reset']:
        assert 'ok' in await command(text)
    assert [(op, arg) for op, arg, _, _ in operations] == [
        ('describe', ''),
        ('resume', '2'),
        ('effort', 'high'),
        ('new', ''),
    ]
    assert len({(conv, binding) for _, _, conv, binding in operations}) == 1
    assert operations[0][2]
    bot.bot_entity.command_settings['plugin_permissions'] = {'author/example/resume': 'admins'}
    assert '/resume' not in await command('/help')
    assert not await command('/resume 3')
    assert operations[-1][0] == 'describe'
    bot.bot_entity.command_settings['builtin'] = {'model': {'enabled': True, 'permission': 'everyone'}}
    assert 'ok' in await command('/model beta')
    assert operations[-1][:2] == ('model', 'beta')
    bot.bot_entity.command_settings['plugin_permissions']['author/example/model'] = 'admins'
    assert '/model' not in await command('/help')
    before = operations.copy()
    assert not await command('/model gamma')
    assert operations == before


@pytest.mark.parametrize('reason', ['group', 'stranger', 'disabled', 'unbound', 'different_route', 'legacy'])
async def test_session_commands_require_private_owner_and_selected_runner(reason):
    bot, _ = session_bot()
    event = make_message_event(
        '/resume 2',
        chat_type='group' if reason == 'group' else 'private',
        chat_id='other' if reason == 'stranger' else '1001',
    )
    route = bot._resolve_eba_event_binding.return_value
    if reason == 'different_route':
        route['target_type'] = 'discard'
    if reason == 'legacy':
        bot.ap.runner_registry.get.return_value.raw_manifest = {}
    if reason == 'disabled':
        bot.bot_entity.command_settings['processors'] = [{'processor_uuid': 'proc-example', 'enabled': False}]
        bot.ap.agent_service.get_agent = AsyncMock(
            return_value={
                'uuid': 'proc-example',
                'kind': 'command_processor',
                'component_ref': 'plugin:author/example',
                'config': {},
            }
        )
    object.__setattr__(event, '_selected_route', route)
    object.__setattr__(event, '_entry_query', SimpleNamespace(_listener_plugins=[] if reason == 'unbound' else None))
    assert await bot._match_plugin_command(event) is None


@pytest.mark.parametrize('kind', ['pipeline', 'agent'])
@pytest.mark.parametrize('private', [True, False])
async def test_legacy_duplicate_cannot_bypass_private_session_owner(kind, private):
    bot, _ = session_bot(kind)
    bot.ap.plugin_connector.list_commands.return_value = [runner_command('author/example', name='resume')]
    event = make_message_event('/resume 2', chat_type='private' if private else 'group', chat_id='other')
    object.__setattr__(event, '_selected_route', bot._resolve_eba_event_binding.return_value)
    object.__setattr__(event, '_entry_query', SimpleNamespace(_listener_plugins=None))
    assert await bot._match_plugin_command(event) is None
    assert 'Duplicate /resume' in bot.logger.warning.await_args.args[0]


def runner_command(owner='author/demo', name='sessions', runner='default'):
    from langbot_plugin.api.definition.components.manifest import ComponentManifest

    return ComponentManifest(
        owner=owner,
        rel_path=f'components/commands/{name}.yaml',
        manifest={
            'apiVersion': 'v1',
            'kind': 'Command',
            'metadata': {'name': name, 'label': {'en_US': name}, 'description': {'en_US': f'List for {owner}'}},
            'spec': {'runner': runner},
        },
    )


def bind_runner(bot, runner_id):
    config = {'runner': {'id': runner_id}, 'runner_config': {runner_id: {}}}
    pipeline = SimpleNamespace(pipeline_entity=SimpleNamespace(config={'ai': config}))
    bot.ap.pipeline_mgr = SimpleNamespace(get_pipeline_by_uuid=AsyncMock(return_value=pipeline))
    bot.ap.agent_service.get_agent = AsyncMock(return_value={'kind': 'agent', 'config': config})
    bot.ap.runner_registry = SimpleNamespace(list_runners=AsyncMock(return_value=[SimpleNamespace(id=runner_id)]))


@pytest.mark.parametrize('kind', ['agent', 'pipeline'])
async def test_runner_commands_follow_each_route_and_help_permissions(kind):
    from langbot.pkg.command.builtin import _help

    bot = make_bot({'prefixes': ['!'], 'plugin_permissions': {'author/demo/sessions': 'admins'}})
    bot.ap.plugin_connector.list_commands.return_value = [runner_command(), runner_command('author/other')]
    event = make_message_event('!sessions page 2')
    query = SimpleNamespace(_listener_plugins=['author/demo', 'author/other'])
    object.__setattr__(event, '_entry_query', query)
    object.__setattr__(event, '_selected_route', {'target_type': kind, 'target_uuid': 'target'})
    settings = bot.bot_entity.command_settings
    bind_runner(bot, 'plugin:author/demo/default')
    assert '!sessions' not in await _help(bot, event, settings, False)
    assert '!sessions — List for author/demo' in await _help(bot, event, settings, True)
    assert await bot._try_handle_plugin_command(event, Mock())
    assert bot._record_event_route_trace.await_args.kwargs['failure_code'] == 'command_permission_denied'

    bind_runner(bot, 'plugin:author/other/default')
    assert (await bot._match_plugin_command(event))[:3] == ('author/other', 'sessions', 'sessions page 2')
    assert '!sessions — List for author/other' in await _help(bot, event, settings, False)
    query._listener_plugins = ['author/demo']
    assert await bot._match_plugin_command(event) is None
    query._listener_plugins = None
    settings['processors'] = [{'plugin_id': 'author/other', 'enabled': False}]
    assert await bot._match_plugin_command(event) is None


@pytest.mark.parametrize('scope', [None, '', ' default', 'author/demo/default', ['default'], {}, 'other'])
async def test_runner_scope_never_becomes_global(scope):
    bot = make_bot({'processors': [{'plugin_id': 'author/demo'}]})
    bind_runner(bot, 'plugin:author/demo/default')
    bot.ap.plugin_connector.list_commands.return_value = [runner_command(runner=scope)]
    event = make_message_event('/sessions')
    assert await bot._match_plugin_command(event) is None
    object.__setattr__(event, '_selected_route', {'target_type': 'pipeline', 'target_uuid': 'target'})
    assert await bot._match_plugin_command(event) is None


async def test_unknown_runner_and_lookup_failures_keep_ordinary_commands():
    bot = make_bot({'processors': [{'plugin_id': 'author/demo'}]})
    bind_runner(bot, 'plugin:author/demo/default')
    bot.ap.plugin_connector.list_commands.return_value = [runner_command(), FakeCommandManifest('author/demo', 'ping')]
    event = make_message_event('/sessions')
    route = {'target_type': 'workflow', 'target_uuid': 'target'}
    object.__setattr__(event, '_selected_route', route)
    assert await bot._match_plugin_command(event) is None
    route['target_type'] = 'pipeline'
    bot.ap.runner_registry.list_runners.return_value = []
    assert await bot._match_plugin_command(event) is None
    bot.ap.pipeline_mgr.get_pipeline_by_uuid.side_effect = RuntimeError('unavailable')
    assert await bot._match_plugin_command(event) is None
    ping = make_message_event('/ping')
    object.__setattr__(ping, '_selected_route', route)
    assert (await bot._match_plugin_command(ping))[1] == 'ping'


async def test_scoped_command_dispatch_and_legacy_fallback_are_isolated():
    from langbot_plugin.api.definition.components.command.command import Command
    from langbot_plugin.api.entities.builtin.command.context import CommandReturn, ExecuteContext

    bot = make_bot({'processors': [{'plugin_id': 'author/demo'}]})
    bind_runner(bot, 'plugin:author/demo/default')
    event = make_message_event('/sessions abc')
    object.__setattr__(event, '_selected_route', {'target_type': 'agent', 'target_uuid': 'target'})
    connector = bot.ap.plugin_connector
    manifest = runner_command()
    connector.list_commands.return_value = [type(manifest).model_validate(manifest.model_dump(mode='json'))]
    sent = []
    handler = Command()

    @handler.subcommand('*')
    async def sessions(self, ctx):
        yield CommandReturn(text=f'Sessions for {ctx.crt_params[0]}')

    async def execute(ctx, bound_plugins):
        sent.append((ctx, bound_plugins))
        incoming = ExecuteContext.model_validate(ctx.model_dump(mode='json'))
        async for result in handler._execute(incoming):
            yield result

    connector.execute_command = execute
    bot.ap.cmd_mgr.is_admin.return_value = True
    adapter = SimpleNamespace(reply_message=AsyncMock())
    await bot._try_handle_plugin_command(event, adapter)
    assert adapter.reply_message.await_args.kwargs['message'][0].text == 'Sessions for abc'
    assert len(sent) == 1
    ctx, owners = sent[0]
    assert ctx.command == 'sessions' and owners == ['author/demo']
    assert [r.error async for r in bot.ap.cmd_mgr.execute_command(ctx)][0] is not None
    connector.list_commands.return_value = [runner_command(runner='changed')]
    changed = bot.ap.cmd_mgr.execute_command(ctx, owners, runner_id='plugin:author/demo/default')
    assert [r.error async for r in changed][0] is not None
    assert len(sent) == 1
    connector.list_commands.return_value.append(FakeCommandManifest('author/global', 'sessions'))
    assert [r.text async for r in bot.ap.cmd_mgr.execute_command(ctx)] == ['Sessions for abc']
    assert sent[-1][1] == ['author/global']


async def test_runner_commands_respect_builtin_aliases_and_plugin_order():
    from langbot.pkg.command.builtin import _help

    bot = make_bot()
    bind_runner(bot, 'plugin:author/demo/default')
    bot.ap.plugin_connector.list_commands.return_value = [
        runner_command(name='reset'),
        runner_command(),
        FakeCommandManifest('author/other', 'sessions'),
    ]
    query = SimpleNamespace(_listener_plugins=['author/other', 'author/demo'])
    event = make_message_event('/reset')
    object.__setattr__(event, '_entry_query', query)
    object.__setattr__(event, '_selected_route', {'target_type': 'pipeline', 'target_uuid': 'target'})
    assert (await bot._match_plugin_command(event))[:2] == ('', 'new')
    help_text = await _help(bot, event, bot.bot_entity.command_settings, True)
    assert '/reset —' not in help_text
    assert help_text.count('/sessions —') == 1
    assert '/sessions — List for author/demo' not in help_text
    query._listener_plugins.reverse()
    assert '/sessions — List for author/demo' in await _help(bot, event, bot.bot_entity.command_settings, True)
