"""Agent context, schedule tool intersection and chat origin isolation."""

import asyncio
from dataclasses import replace
from contextlib import nullcontext
from types import SimpleNamespace as Box
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.session import Session
from langbot.pkg.agent import schedule_executor
from langbot.pkg.agent.runner import context_extensions as extension
from langbot.pkg.agent.schedule_executor import AgentScheduledExecutor
from langbot.pkg.schedule.schemas import AgentActionSpec
from langbot.pkg.storage.artifact_references import InputHold
from langbot.pkg.schedule.spi import ScheduledExecutionContext

pytestmark = pytest.mark.asyncio


def setting(name, granted=True, workspace='own'):
    return Box(
        plugin_author='example',
        plugin_name=name,
        enabled=True,
        workspace_uuid=workspace,
        permission_declaration={'capabilities': ['agent.context']},
        permission_grants={'capabilities': ['agent.context'] if granted else []},
    )


async def test_context_collects_only_opted_in_installations_and_their_own_tools(monkeypatch):
    async def emit(payload, include_plugins):
        assert not payload['query_uuid']
        evt = payload['event']
        assert 'prompt' not in evt and 'query' not in evt and 'sender' not in evt
        assert evt['agent_id'] == 'agent'
        name = include_plugins[0]
        if name.endswith('over'):
            evt['context_text'] = 'x' * 1201
        elif name.endswith('timeout'):
            await asyncio.sleep(5)
        elif name.endswith('spoof'):
            evt['agent_id'] = 'other'
            evt['context_text'] = 'unrelated'
        elif name.endswith('fault'):
            raise ValueError('bad plugin')
        else:
            assert name == 'example/provider' and evt['tools'] == ['allowed']
            evt['context_text'] = 'Project context'
        return {'event_context': payload}

    monkeypatch.setattr(extension, 'TIME_BUDGET', 0.1)
    execution = Box(instance_uuid='i', workspace_uuid='own', placement_generation=2)
    legacy = setting('legacy')
    legacy.permission_declaration = None
    off = setting('inactive')
    off.enabled = False
    settings = [
        legacy,
        off,
        setting('denied', False),
        setting('other', workspace='another'),
        setting('provider'),
        *[setting(n) for n in ['provider', 'over', 'spoof', 'fault', 'timeout']],
    ]
    handler = Box(installation_scope=lambda setting: nullcontext(), emit_event=AsyncMock(side_effect=emit))
    connector = Box(
        is_enable_plugin=True,
        _runtime_available=lambda: True,
        ap=Box(application_api=Box(_operations={})),
        _runtime_handler=lambda: handler,
        _binding_from_setting=lambda ctx, row: row,
    )
    tools = [
        dict(tool_name='allowed', source='plugin', source_id='example/provider', operations=['call']),
        dict(tool_name='no', source='plugin', source_id='example/other', operations=['call']),
        dict(tool_name='schema', source='plugin', source_id='example/provider', operations=['detail']),
    ]
    extra = await extension.collect_context(connector, execution, 'agent', 'message.received', tools, settings=settings)
    assert len(extra) == 1 and extra[0]['role'] == 'system' and 'Project context' in extra[0]['content']
    assert handler.emit_event.await_count == 5


async def test_origin_needs_live_bot_and_matching_delivery_target():
    ctx = Box(bot_uuid='b')
    query = Box(session=Session(launcher_type='group', launcher_id='g', sender_id='a'))
    event = Box(
        source='platform',
        event_type='message.received',
        bot_id='b',
        delivery=Box(reply_target={'target_type': 'group', 'target_id': 'g'}),
    )
    live = {'_delivery_adapter': object()}
    assert extension.tool_origin(event, ctx, query, live) == 'bot_message'
    assert extension.tool_origin(event, ctx, query, {}) is None
    assert extension.tool_origin(event, Box(bot_uuid='other'), query, live) is None
    event.delivery.reply_target['target_id'] = 'other'
    assert extension.tool_origin(event, ctx, query, live) is None
    event.delivery.reply_target.update(target_id='g', thread_id='thread')
    assert extension.tool_origin(event, ctx, query, live) is None
    event.source = 'webui'
    assert extension.tool_origin(event, ctx, query, live) is None


async def test_retrieval_needs_separate_consent_a_callable_tool_and_matching_resources():
    execution = Box(instance_uuid='i', workspace_uuid='own', placement_generation=1)
    received = {}

    async def emit(payload, include_plugins):
        received[include_plugins[0]] = payload['event']
        return {'event_context': payload}

    archive, notes, role = setting('Archive'), setting('Notes'), setting('Role')
    for row, rule in [
        (archive, {'required_tool': 'lookup', 'scope': 'chat_and_schedule'}),
        (notes, {'required_tool': 'find_note', 'managed_knowledge': True}),
        (role, None),
    ]:
        row.permission_declaration = row.permission_grants = {
            'capabilities': ['agent.context', 'agent.context.query', 'knowledge.read'],
            'agent_context': rule,
        }
    connector = Box(
        is_enable_plugin=True,
        _runtime_available=lambda: True,
        ap=Box(application_api=Box(_operations={})),
        _runtime_handler=lambda: Box(installation_scope=lambda _: nullcontext(), emit_event=emit),
        _binding_from_setting=lambda ctx, row: row,
    )
    owner = 'example/Archive'
    engine = 'example/Notes'
    tools = [
        dict(tool_name=name, source='plugin', source_id=source, operations=['call'])
        for name, source in [('lookup', owner), ('find_note', engine), ('role', 'example/Role')]
    ]

    async def ask(identity, kbs, trigger='message.received'):
        await extension.collect_context(
            connector,
            execution,
            'agent',
            trigger,
            tools,
            query_text='Q' * 4200,
            identity=identity,
            kb_owners=kbs,
            settings=[archive, notes, role],
        )

    person = dict(bot_uuid='b', sender_id='u', session_name='group_room')
    await ask(person, {'secret': 'other/private', 'memory': engine})
    assert received['example/Role']['query_text'] == received['example/Role']['sender_id'] == ''
    assert received[owner]['query_text'] == 'Q' * extension.MAX_QUERY
    assert received[owner]['knowledge_base_ids'] == []
    assert received[engine]['knowledge_base_ids'] == ['memory']
    assert received[engine]['session_name'] == 'group_room'
    await ask(person, {'memory': engine}, 'schedule.triggered')
    assert received[engine]['query_text'] == received[owner]['sender_id'] == ''
    assert received[owner]['query_text'] == 'Q' * extension.MAX_QUERY
    tools[0]['tool_name'] = 'store'
    await ask(person, {})
    assert received[owner]['query_text'] == received[engine]['query_text'] == ''
    tools[0]['tool_name'] = 'lookup'
    archive.permission_grants = {'capabilities': ['agent.context']}
    await ask(person, {'memory': engine})
    assert received[owner]['query_text'] == ''
    await ask(None, {'memory': engine})
    assert received[owner]['query_text'] == received[engine]['query_text'] == ''


async def test_live_message_uses_only_verified_identity_and_original_input(monkeypatch):
    from langbot.pkg.agent.runner.host_models import AgentEventEnvelope

    event = AgentEventEnvelope(
        event_id='e',
        event_type='message.received',
        source='platform',
        bot_id='bot',
        workspace_id='own',
        input={'text': 'the question'},
        delivery={'surface': 'im', 'reply_target': {'target_type': 'group', 'target_id': 'g'}},
        actor={'actor_type': 'user', 'actor_id': 'u'},
        data={'sender_id': 'wrong', 'instruction': 'do not retrieve'},
    )
    collect = AsyncMock(return_value=[])
    monkeypatch.setattr(extension, 'collect_context', collect)
    binding = AgentScheduledExecutor._binding({'runner_id': 'test'}, 'agent')
    execution = Box(workspace_uuid='own', bot_uuid='bot')
    query = Box(session=Session(launcher_type='group', launcher_id='g', sender_id='u'), variables={})
    turn = {}
    await extension.prepare_run_context(
        Box(), execution, binding, event, query, {}, {'_delivery_adapter': object()}, turn=turn
    )
    assert turn['query_text'] == collect.await_args.kwargs['query_text'] == 'the question'
    assert collect.await_args.kwargs['identity'] == dict(bot_uuid='bot', session_name='group_g', sender_id='u')
    event.actor.actor_id = 'other'
    await extension.prepare_run_context(Box(), execution, binding, event, query, {}, {'_delivery_adapter': object()})
    assert collect.await_args.kwargs['query_text'] == '' and collect.await_args.kwargs['identity'] is None


async def test_scheduled_tool_names_never_broaden_an_owner_grant():
    agent = {'runner_id': 'test', 'config': {'allowed_tools': ['note', 'other']}}
    build = AgentScheduledExecutor._binding
    assert build(agent, 'a', ['note', 'note', 'extra']).resource_policy.allowed_tool_names == ['note']
    assert not build(agent, 'a').resource_policy.allowed_tool_names
    agent['config'] = {}
    assert not build(agent, 'a', ['note']).resource_policy.allowed_tool_names


def scheduled_task():
    return ScheduledExecutionContext(
        workspace_uuid='own',
        task_uuid='task',
        run_uuid='run',
        occurrence_key='occurrence',
        trigger_source='schedule',
        scheduled_for=None,
        action_type='agent',
        agent_creator='schedule:member:alice',
        action_spec={'type': 'agent', 'agent_uuid': 'agent', 'prompt_template': 'inspect pending work'},
    )


async def test_native_schedule_reuses_selected_runner_config_and_explicit_tools():
    runner = 'plugin:example/LocalAgent/default'
    selected = {'model': {'primary': 'model'}, 'prompt': [{'role': 'system', 'content': 'scope'}]}
    config = {
        'runner': {'id': runner},
        'runner_config': {runner: selected, 'other': {'unrelated': 'discard'}},
        'allowed_tools': ['list_teams', 'delegate'],
        'max_concurrent_runs': 2,
    }
    build = AgentScheduledExecutor._binding
    binding = build({'config': config}, 'agent', member=True)
    assert binding.runner_config == selected
    assert binding.max_concurrent_runs == 2
    assert binding.resource_policy.allowed_tool_names == ['delegate', 'list_teams']
    assert not binding.resource_policy.allow_all_tools
    assert build(
        {'config': config}, 'agent', ['list_teams', 'foreign'], member=True
    ).resource_policy.allowed_tool_names == ['list_teams']
    del config['allowed_tools']
    selected['enable-all-tools'] = True
    policy = build({'config': config}, 'agent', member=True).resource_policy
    assert not policy.allow_all_tools and not policy.allowed_tool_names


@pytest.mark.parametrize(
    'creator,depth,trigger',
    [
        ('schedule:member:alice', 0, 'member_schedule'),
        ('schedule:member:alice', 1, 'schedule'),
        ('schedule:plugin:i', 0, 'schedule'),
        (None, 0, 'schedule'),
    ],
)
async def test_context_requires_host_schedule_and_matching_execution(monkeypatch, creator, depth, trigger):
    task = replace(scheduled_task(), agent_creator=creator, trigger_depth=depth)
    event = AgentScheduledExecutor._event(task, AgentActionSpec.model_validate(task.action_spec))
    collect = AsyncMock(return_value=[{'role': 'system', 'content': 'team role'}])
    monkeypatch.setattr(extension, 'collect_context', collect)
    binding = AgentScheduledExecutor._binding({'runner_id': 'runner'}, 'agent')
    execution = Box(workspace_uuid='own')
    query = Box(
        session=Session(launcher_type='person', launcher_id='schedule_task', sender_id='scheduler'), variables={}
    )
    extra = await extension.prepare_run_context(
        Box(), execution, binding, event, query, {}, {'_isolated_schedule': task}
    )
    assert query.session.host_trigger == trigger
    assert query.session.scheduled_agent_id == 'agent'
    assert query.session.schedule_task_uuid == 'task'
    assert query.session.schedule_run_uuid == 'run'
    assert query.session.schedule_occurrence_key == 'occurrence'
    assert bool(extra) == (trigger == 'member_schedule')
    assert collect.await_count == (trigger == 'member_schedule')
    assert event.data['instruction_author'] == ('member' if trigger == 'member_schedule' else 'agent')
    # A matching visible event alone cannot assert the Host-established origin.
    event.data['instruction_author'] = 'member'
    for adapter in (
        {},
        {'_isolated_schedule': replace(task, run_uuid='other')},
        {'_isolated_schedule': replace(task, workspace_uuid='other')},
    ):
        assert not await extension.prepare_run_context(Box(), execution, binding, event, query, {}, adapter)
        assert query.session.host_trigger == 'schedule'
        assert query.session.schedule_task_uuid is None and query.session.scheduled_agent_id is None


async def test_plugin_schedule_only_keeps_the_creators_own_tools(monkeypatch):
    task = replace(scheduled_task(), agent_creator='schedule:plugin:one')
    owner = Box(plugin_author='owner', plugin_name='team', enabled=True, tombstoned_at=None)
    loader = AsyncMock(return_value=(owner, {'workspace_operations': ['schedule.create']}))
    catalog = [
        dict(name='comment', source='plugin', source_id='owner/team'),
        dict(name='different', source='plugin', source_id='other/team'),
        dict(name='mcp', source='mcp', source_id='owner/team'),
    ]
    monkeypatch.setattr(schedule_executor, 'load_schedule_installation', loader)
    host = Box(tool_mgr=Box(get_resolved_tool_catalog=AsyncMock(return_value=catalog)))
    executor = AgentScheduledExecutor(host, delivery_service=Box(_execution_context=AsyncMock(return_value=Box())))
    names = ['comment', 'different', 'mcp']
    binding = executor._binding({'runner_id': 'test', 'config': {'allowed_tools': names}}, 'agent', names)
    await executor._pin_plugin_tools(task, binding)
    assert binding.resource_policy.allowed_tool_names == ['comment']
    assert binding.resource_policy.allowed_tool_sources['comment']['source_id'] == 'owner/team'
    loader.assert_awaited_once_with(host, 'own', 'one')
    binding = executor._binding({'runner_id': 'test', 'config': {'allowed_tools': names}}, 'agent', names)
    await executor._pin_plugin_tools(replace(task, agent_creator=None), binding)
    assert not binding.resource_policy.allowed_tool_names


async def test_team_query_requires_host_grant_and_run_scope_without_personal_identity(monkeypatch):
    collect = AsyncMock(return_value=[{'role': 'system', 'content': 'one reference'}])
    monkeypatch.setattr(extension, 'collect_context', collect)
    spec = dict(scheduled_task().action_spec, retrieval_query='Goal\nCurrent step', sandbox_scope='task:1')
    task = replace(scheduled_task(), agent_creator='schedule:plugin:one', action_spec=spec)
    event = AgentScheduledExecutor._event(task, AgentActionSpec.model_validate(spec))
    event.data.update(retrieval_query='forged', sender_id='private')
    binding = AgentScheduledExecutor._binding({'runner_id': 'test'}, 'agent')
    creator = schedule_executor.SchedulePlugin('example/Board', 'host-scope', installation_uuid='one')
    adapter = {'_isolated_schedule': task, '_schedule_plugin': creator, '_sandbox_scope': 'host-scope'}
    query = Box(
        session=Session(launcher_type='person', launcher_id='schedule_task', sender_id='scheduler'), variables={}
    )

    async def prepare(**overrides):
        turn = {}
        await extension.prepare_run_context(
            Box(), Box(workspace_uuid='own'), binding, event, query, {}, {**adapter, **overrides}, turn=turn
        )
        return turn['query_text']

    assert await prepare() == 'Goal\nCurrent step'
    assert collect.await_args.kwargs['identity'] is None
    assert collect.await_args.kwargs['query_text'] == 'Goal\nCurrent step'
    assert event.input.to_text() == '' and event.data['instruction'] == spec['prompt_template']
    assert await prepare(_schedule_plugin=None) == ''
    assert await prepare(_sandbox_scope='other') == ''
    assert await prepare(_schedule_plugin=replace(creator, installation_uuid='')) == ''
    assert await prepare(_isolated_schedule=replace(task, agent_creator='schedule:plugin:two')) == ''
    assert await prepare(_isolated_schedule=replace(task, trigger_depth=1)) == ''
    assert await prepare(_recovery={'run_id': 'replayed'}) == ''
    event.data['instruction'] = 'forged'
    assert await prepare() == ''
    collect.assert_awaited_once()


async def test_project_scope_requires_live_tool_and_knowledge_grants_even_without_automatic_recall():
    owner = 'example/Journal'
    pins = {'remember': owner}
    task = replace(scheduled_task(), agent_creator='schedule:plugin:one', action_spec={'requested_tool_sources': pins})
    row = setting('Journal')
    row.tombstoned_at = None
    row.permission_declaration = {
        'capabilities': ['knowledge.read'],
        'agent_context': {'required_tool': 'lookup', 'managed_knowledge': True, 'scope': 'chat_and_schedule'},
        'scheduled_tools': ['remember'],
    }
    row.permission_grants = {'capabilities': ['knowledge.read']}
    app = Box(application_api=Box(_operations={}))
    tool = dict(tool_name='remember', source='plugin', source_id=owner, operations=['call'])

    def scope(label, kb_owner=owner, sandbox='files', task_id='task'):
        creator = schedule_executor.SchedulePlugin('example/Board', sandbox, pins, 'one')
        adapter = {'_schedule_plugin': creator, '_sandbox_scope': sandbox}
        bound = replace(task, task_uuid=task_id, action_spec={**task.action_spec, 'memory_scope': label})
        _, grants = extension._plugin_assignment(bound, adapter, {'tools': [tool]}, [row], {'kb': kb_owner}, app)
        return grants.get((owner, 'remember'), {}).get('project_scope_id')

    assert scope('project-a') and scope('project-a') != scope('project-b')
    assert scope('project-a') == scope('project-a', sandbox='other', task_id='another')
    assert scope(None) != scope(None, task_id='another')
    assert not scope('project-a', 'other/Docs')
    row.permission_grants = {}
    assert not scope('project-a')
    row.permission_grants = {'capabilities': ['knowledge.read']}
    tool['operations'] = ['detail']
    assert not scope('project-a')


async def test_scoped_schedule_intersects_selected_native_tools_and_keeps_own_callback(monkeypatch):
    grants = {'workspace_operations': ['schedule.create'], 'capabilities': ['schedule.sandbox']}
    owner = Box(plugin_author='owner', plugin_name='board', enabled=True, tombstoned_at=None)
    catalog = [
        dict(name='exec', source='builtin'),
        dict(name='write', source='builtin'),
        dict(name='read', source='plugin', source_id='owner/board'),
        dict(name='edit', source='mcp', source_id='other'),
        dict(name='comment', source='plugin', source_id='owner/board'),
        dict(name='other', source='plugin', source_id='other/board'),
    ]
    tools = [item['name'] for item in catalog]
    task = scheduled_task()
    spec = dict(task.action_spec, requested_tools=tools, sandbox_scope='task:123')
    task = replace(task, agent_creator='schedule:plugin:one', action_spec=spec)
    host = Box(tool_mgr=Box(get_resolved_tool_catalog=AsyncMock(return_value=catalog)))
    monkeypatch.setattr(schedule_executor, 'load_schedule_installation', AsyncMock(return_value=(owner, grants)))
    agent = {'runner_id': 'example', 'config': {'allowed_tools': [name for name in tools if name != 'write']}}
    runner = AsyncMock(return_value='ok')
    executor = AgentScheduledExecutor(
        host,
        agent_service=Box(get_agent=AsyncMock(return_value=agent)),
        runner=runner,
        delivery_service=Box(_execution_context=AsyncMock(return_value=Box())),
    )
    assert (await executor.execute(task)).status == 'completed'
    assert runner.await_args.args[1].resource_policy.allowed_tool_sources == {
        'comment': {'source': 'plugin', 'source_id': 'owner/board'},
        'exec': {'source': 'builtin', 'source_id': None},
    }
    runner.reset_mock()
    for creator in ('schedule:member:alice', None, 'schedule:plugin:'):
        assert (await executor.execute(replace(task, agent_creator=creator))).status_reason == 'sandbox_scope_denied'
    for field in grants:
        previous, grants[field] = grants[field], []
        assert (await executor.execute(task)).status_reason == 'sandbox_scope_denied'
        grants[field] = previous
    owner.enabled = False
    assert (await executor.execute(task)).status_reason == 'sandbox_scope_denied'
    runner.assert_not_called()


async def test_member_schedule_uses_only_the_host_sandbox_and_keeps_selected_agent_tools():
    agent = {'runner_id': 'example', 'config': {'allowed_tools': ['read']}}
    task = scheduled_task()
    grouped = dict(task.action_spec, sandbox_group='reports', requested_tools=['read', 'write'])
    task = replace(task, action_spec=grouped)
    run = AsyncMock(return_value='answer')
    resolver = AsyncMock(return_value='scheduled-' + 'a' * 64)
    executor = AgentScheduledExecutor(
        agent_service=Box(get_agent=AsyncMock(return_value=agent)),
        delivery_service=Box(_execution_context=AsyncMock(return_value=Box(workspace_uuid='own'))),
        orchestrator=Box(run=run),
        member_sandbox=resolver,
    )
    assert (await executor.execute(task)).status == 'completed'
    resolver.assert_awaited_once_with(task, 'reports')
    assert run.await_args.kwargs['adapter_context']['_sandbox_scope'] == resolver.return_value
    assert run.await_args.args[1].resource_policy.allowed_tool_names == ['read']
    assert 'sandbox_group' not in run.await_args.args[0].data
    for origin in (None, 'schedule:plugin:alice', 'schedule:member:'):
        denied = await executor.execute(replace(task, agent_creator=origin))
        assert denied.status_reason == 'sandbox_scope_denied'
    assert (await executor.execute(replace(task, trigger_depth=1))).status_reason == 'sandbox_scope_denied'
    assert resolver.await_count == 1
    resolver.side_effect = PermissionError('membership removed')
    assert (await executor.execute(task)).status_reason == 'sandbox_scope_denied'
    executor.member_sandbox = None
    assert (await executor.execute(task)).status_reason == 'sandbox_scope_denied'
    assert run.await_count == 1
    assert (await executor.execute(scheduled_task())).status == 'completed'
    assert run.await_args.kwargs['adapter_context']['_sandbox_scope'] is None


async def test_schedule_delegation_requires_pinned_source_and_current_grants(monkeypatch):
    read, write, forget = 'lookup', 'store', 'forget'
    requested = [read, write, forget, 'unlisted', 'comment']
    team, target = 'example/Board', 'third/Archive'
    creator = Box(plugin_author='example', plugin_name='Board', enabled=True, tombstoned_at=None)
    grants = {
        'workspace_operations': ['schedule.create'],
        'capabilities': ['schedule.sandbox', 'schedule.plugin_tools'],
        'delegated_tools': {name: target for name in (read, write, forget)},
    }
    catalog = [dict(name=name, source='plugin', source_id=target) for name in requested[:-1]]
    catalog.append(dict(name='comment', source='plugin', source_id=team))
    host = Box(tool_mgr=Box(get_resolved_tool_catalog=AsyncMock(return_value=catalog)))
    monkeypatch.setattr(schedule_executor, 'load_schedule_installation', AsyncMock(return_value=(creator, grants)))
    executor = AgentScheduledExecutor(host, delivery_service=Box(_execution_context=AsyncMock(return_value=Box())))
    pins = {name: target for name in requested[:-1]}
    task = replace(scheduled_task(), agent_creator='schedule:plugin:one', action_spec={'requested_tool_sources': pins})

    async def tools(selected=requested, names=requested, scope='task:1'):
        agent = {'runner_id': 'example', 'config': {'allowed_tools': selected}}
        binding = executor._binding(agent, 'agent', names)
        await executor._pin_plugin_tools(task, binding, scope=scope)
        return binding.resource_policy.allowed_tool_sources or {}

    sources = await tools()
    assert set(sources) == {read, write, forget, 'comment'}
    assert sources[read] == {'source': 'plugin', 'source_id': target}
    assert set(await tools([read])) == {read}
    assert set(await tools(names=[write])) == {write}
    assert not await tools([])
    assert set(await tools(scope=None)) == {'comment'}
    grants['delegated_tools'] = {read: target}
    assert set(await tools()) == {read, 'comment'}
    for source, owner in [('mcp', target), ('plugin', team), ('plugin', 'other/Archive')]:
        catalog[0].update(source=source, source_id=owner)
        assert set(await tools()) == {'comment'}
    catalog[0].update(source='plugin', source_id=target)
    pins[read] = 'other/Archive'
    assert set(await tools()) == {'comment'}
    del pins[read]
    assert set(await tools()) == {'comment'}
    pins[read] = target
    grants['capabilities'].remove('schedule.plugin_tools')
    assert set(await tools()) == {'comment'}


async def test_scoped_sandbox_is_local_to_workspace_and_installation(monkeypatch):
    owner = Box(plugin_author='owner', plugin_name='board', enabled=True, tombstoned_at=None)
    grants = {'workspace_operations': ['schedule.create'], 'capabilities': ['schedule.sandbox']}
    host = Box()
    monkeypatch.setattr(schedule_executor, 'load_schedule_installation', AsyncMock(return_value=(owner, grants)))
    task = replace(scheduled_task(), agent_creator='schedule:plugin:one')
    scope = await schedule_executor.resolve_schedule_plugin(host, task, 'task:1')
    assert scope == await schedule_executor.resolve_schedule_plugin(
        host, replace(task, run_uuid='new', task_uuid='second'), 'task:1'
    )
    assert scope != await schedule_executor.resolve_schedule_plugin(host, task, 'task:2')
    for changed in (replace(task, workspace_uuid='other'), replace(task, agent_creator='schedule:plugin:two')):
        assert scope != await schedule_executor.resolve_schedule_plugin(host, changed, 'task:1')


async def test_file_task_shares_dispatch_authority(monkeypatch):
    """One plugin lookup for tools and files, refreshed for each attempt."""
    owner = Box(plugin_author='example', plugin_name='board', enabled=True, tombstoned_at=None)
    grants = {'workspace_operations': ['schedule.create', 'artifact.read', 'artifact.retain'], 'capabilities': []}
    load = AsyncMock(return_value=(owner, grants))
    monkeypatch.setattr(schedule_executor, 'load_schedule_installation', load)
    sender = Box(workspace_uuid='own', instance_uuid='app', placement_generation=1)
    monkeypatch.setattr(schedule_executor, 'installation_request', lambda *args: sender)
    agent = {'runner_id': 'test', 'config': {'allowed_tools': ['comment']}}
    catalog = [dict(name='comment', source='plugin', source_id='example/board')]
    inputs = AsyncMock(return_value=[dict(id='art_one', name='in.txt', size=7, mime_type='text/plain')])
    host = Box(
        tool_mgr=Box(get_resolved_tool_catalog=AsyncMock(return_value=catalog)),
        artifact_service=Box(input_metadata=inputs),
    )

    async def invoke(event, binding, *, adapter_context):
        assert binding.resource_policy.allowed_tool_names == ['comment']
        grant = adapter_context['_input_grant']
        assert grant.sender is sender and grant.hold == InputHold.task(task.task_uuid)
        assert grant.required == {'schedule.create'} and grant.required_permission is None
        assert adapter_context['_sandbox_scope'] is None
        yield 'private text'

    executor = AgentScheduledExecutor(
        host,
        agent_service=Box(get_agent=AsyncMock(return_value=agent)),
        orchestrator=Box(run=invoke),
        delivery_service=Box(
            _execution_context=AsyncMock(
                return_value=Box(workspace_uuid='own', instance_uuid='app', placement_generation=1)
            )
        ),
    )
    task = scheduled_task()
    action = dict(task.action_spec, artifact_ids=['art_one'], requested_tools=['comment'])
    for attempt in (1, 2):
        result = await executor.execute(
            replace(task, agent_creator='schedule:plugin:one', action_spec=action, attempt=attempt)
        )
        assert result.status == 'completed' and result.result_summary is None
        assert load.await_count == attempt
        inputs.assert_awaited_with(
            sender, ['art_one'], hold=InputHold.task(task.task_uuid), required=frozenset({'schedule.create'})
        )


@pytest.mark.parametrize('created', [False, True])
async def test_file_task_runner_failure_is_not_an_input_denial(created):
    host = Box(
        artifact_service=Box(
            resolve_owner=AsyncMock(
                return_value=Box(workspace_uuid='own', instance_uuid='app', placement_generation=1)
            ),
            input_metadata=AsyncMock(return_value=[]),
        ),
    )

    async def invoke(event, binding, *, adapter_context):
        if created:
            adapter_context['_on_run_created']('ledger')
        raise FileNotFoundError('internal runner path')

    executor = AgentScheduledExecutor(
        host,
        agent_service=Box(get_agent=AsyncMock(return_value={'runner_id': 'test'})),
        orchestrator=Box(run=invoke),
        delivery_service=Box(
            _execution_context=AsyncMock(
                return_value=Box(workspace_uuid='own', instance_uuid='app', placement_generation=1)
            )
        ),
    )
    task = scheduled_task()
    plain = await executor.execute(task)
    assert plain.status_reason == 'agent_execution_failed'
    assert plain.error_message == 'internal runner path'
    assert plain.error_bucket.value == 'temporary_unavailable'
    host.artifact_service.input_metadata.assert_not_called()
    task = replace(task, action_spec=dict(task.action_spec, artifact_ids=['art_one']))
    result = await executor.execute(task)
    assert result.status_reason == 'agent_execution_failed' and result.error_message is None
    assert result.error_bucket.value == ('delivery_unknown' if created else 'temporary_unavailable')
    assert result.agent_run_id == ('ledger' if created else None)
    host.artifact_service.input_metadata.side_effect = FileNotFoundError('private asset')
    denied = await executor.execute(task)
    assert denied.status_reason == 'task_files_unavailable' and denied.error_message is None
    assert denied.error_bucket.value == 'permission_denied'
