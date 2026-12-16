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
        *[setting(n) for n in ['provider', 'over', 'spoof', 'fault', 'timeout']],
    ]
    handler = Box(installation_scope=lambda setting: nullcontext(), emit_event=AsyncMock(side_effect=emit))
    connector = Box(
        is_enable_plugin=True,
        _runtime_available=lambda: True,
        ap=Box(application_api=Box(_operations={})),
        _prepare_workspace_context=AsyncMock(return_value=(execution, settings)),
        _runtime_handler=lambda: handler,
        _binding_from_setting=lambda ctx, row: row,
    )
    tools = [
        dict(tool_name='allowed', source='plugin', source_id='example/provider', operations=['call']),
        dict(tool_name='no', source='plugin', source_id='example/other', operations=['call']),
        dict(tool_name='schema', source='plugin', source_id='example/provider', operations=['detail']),
    ]
    extra = await extension.collect_context(connector, execution, 'agent', 'message.received', tools)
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
    loader = AsyncMock(return_value=Box(plugin_author='owner', plugin_name='team', enabled=True, tombstoned_at=None))
    monkeypatch.setattr(schedule_executor, 'load_installation', loader)
    monkeypatch.setattr(
        schedule_executor, 'effective_grants', lambda *args: {'workspace_operations': ['schedule.create']}
    )
    catalog = [
        dict(name='comment', source='plugin', source_id='owner/team'),
        dict(name='different', source='plugin', source_id='other/team'),
        dict(name='mcp', source='mcp', source_id='owner/team'),
    ]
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


async def test_scoped_schedule_intersects_selected_native_tools_and_keeps_own_callback(monkeypatch):
    grants = {'workspace_operations': ['schedule.create'], 'capabilities': ['schedule.sandbox']}
    owner = Box(plugin_author='owner', plugin_name='board', enabled=True, tombstoned_at=None)
    monkeypatch.setattr(schedule_executor, 'load_installation', AsyncMock(return_value=owner))
    monkeypatch.setattr(schedule_executor, 'effective_grants', lambda *_: grants)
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


async def test_scoped_sandbox_is_local_to_workspace_and_installation(monkeypatch):
    monkeypatch.setattr(
        schedule_executor,
        'load_installation',
        AsyncMock(return_value=Box(plugin_author='owner', plugin_name='board', enabled=True, tombstoned_at=None)),
    )
    monkeypatch.setattr(
        schedule_executor,
        'effective_grants',
        lambda *_: {
            'workspace_operations': ['schedule.create'],
            'capabilities': ['schedule.sandbox'],
        },
    )
    task = replace(scheduled_task(), agent_creator='schedule:plugin:one')
    scope = await schedule_executor.resolve_schedule_plugin(None, task, 'task:1')
    assert scope == await schedule_executor.resolve_schedule_plugin(
        None, replace(task, run_uuid='new', task_uuid='second'), 'task:1'
    )
    assert scope != await schedule_executor.resolve_schedule_plugin(None, task, 'task:2')
    for changed in (replace(task, workspace_uuid='other'), replace(task, agent_creator='schedule:plugin:two')):
        assert scope != await schedule_executor.resolve_schedule_plugin(None, changed, 'task:1')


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
