"""Unit tests for ToolManager schema generation, dispatch, catalog resolution, tracing, and shutdown."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable

import langbot_plugin.api.entities.builtin.resource.tool as resource_tool
import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.provider.tools.errors import ToolExecutionDeniedError, ToolNotFoundError
from langbot.pkg.provider.tools.toolmgr import ToolManager
from langbot.pkg.telemetry import execution as telemetry_execution
from langbot.pkg.telemetry import trace as telemetry_trace


_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)


def _llm_tool(
    name: str,
    *,
    description: str | None = None,
    human_desc: str | None = None,
    parameters: dict[str, Any] | None = None,
) -> resource_tool.LLMTool:
    desc = description if description is not None else f'Run {name}'
    return resource_tool.LLMTool(
        name=name,
        human_desc=human_desc if human_desc is not None else desc,
        description=desc,
        parameters=parameters if parameters is not None else {'type': 'object', 'properties': {}},
        func=lambda **kwargs: {},
    )


@dataclass
class _ToolSpec:
    tool: resource_tool.LLMTool
    source: str
    source_id: str | None = None
    source_name: str = 'LangBot'
    result: Any = None
    error: BaseException | None = None
    handler: Callable[[dict[str, Any], Any, str | None], Any] | None = None


class _FakeToolLoader:
    """In-memory ToolLoader stand-in implementing the public loader signatures."""

    def __init__(
        self,
        kind: str,
        entries: list[_ToolSpec] | None = None,
        *,
        recognized_names: set[str] | None = None,
        sandbox_names: set[str] | None = None,
    ) -> None:
        self.kind = kind
        self.entries = list(entries or [])
        self.recognized_names = set(recognized_names or set())
        self.sandbox_names = set(sandbox_names or set())
        self.invocations: list[tuple[str, dict[str, Any], str | None]] = []
        self.shutdown_count = 0

    def _matches(
        self,
        name: str | None = None,
        *,
        source_id: str | None = None,
        sandbox_available: bool | None = None,
    ) -> list[_ToolSpec]:
        matched: list[_ToolSpec] = []
        for entry in self.entries:
            if name is not None and entry.tool.name != name:
                continue
            if source_id is not None and entry.source_id != source_id:
                continue
            if sandbox_available is False and entry.tool.name in self.sandbox_names:
                continue
            matched.append(entry)
        return matched

    async def get_tools(
        self, *args: Any, sandbox_available: bool | None = None, **kwargs: Any
    ) -> list[resource_tool.LLMTool]:
        return [entry.tool for entry in self._matches(sandbox_available=sandbox_available)]

    async def get_tool_catalog(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                'name': entry.tool.name,
                'description': entry.tool.description,
                'human_desc': entry.tool.human_desc,
                'parameters': entry.tool.parameters,
                'source': entry.source,
                'source_name': entry.source_name,
                'source_id': entry.source_id,
            }
            for entry in self.entries
        ]

    async def get_tool(
        self,
        *args: Any,
        source_id: str | None = None,
        sandbox_available: bool | None = None,
    ) -> resource_tool.LLMTool | None:
        # MCP passes (context, name); platform passes (name, host_context); others pass (name,)
        name = args[1] if self.kind == 'mcp' else args[0]
        matches = self._matches(name, source_id=source_id, sandbox_available=sandbox_available)
        return matches[0].tool if matches else None

    async def has_tool(
        self,
        *args: Any,
        source_id: str | None = None,
        sandbox_available: bool | None = None,
    ) -> bool:
        name = args[1] if self.kind == 'mcp' else args[0]
        return bool(self._matches(name, source_id=source_id, sandbox_available=sandbox_available))

    async def invoke_tool(
        self,
        name: str,
        parameters: dict[str, Any],
        query: Any,
        *,
        source_id: str | None = None,
    ) -> Any:
        self.invocations.append((name, dict(parameters), source_id))
        matches = self._matches(name, source_id=source_id)
        if not matches:
            raise ToolNotFoundError(name)
        entry = matches[0]
        if entry.error is not None:
            raise entry.error
        if entry.handler is not None:
            return entry.handler(parameters, query, source_id)
        return entry.result

    def recognizes_tool(self, name: str) -> bool:
        return name in self.recognized_names or any(entry.tool.name == name for entry in self.entries)

    def is_sandbox_tool(self, name: str) -> bool:
        return name in self.sandbox_names

    async def shutdown(self) -> None:
        self.shutdown_count += 1


class _RecordingTelemetrySender:
    def __init__(self) -> None:
        self.telemetry_config = {'url': 'https://space.example.test', 'execution_trace': 'all'}
        self.sent: list[dict[str, Any]] = []

    async def send(self, payload: dict[str, Any]) -> bool:
        self.sent.append(payload)
        return True


class _RecordingMonitoringService:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def record_tool_call(self, context: Any, **kwargs: Any) -> None:
        self.records.append({'context': context, **kwargs})


class _RecordingPluginConnector:
    def __init__(self) -> None:
        self.bound_contexts: list[ExecutionContext] = []

    async def require_workspace_context(self, context: ExecutionContext) -> ExecutionContext:
        self.bound_contexts.append(context)
        return context


def _make_query(*, run_id: str | None = None, bot_uuid: str | None = None) -> SimpleNamespace:
    query = SimpleNamespace(
        _execution_context=_CONTEXT,
        bot_uuid=bot_uuid,
        pipeline_uuid=None,
        query_uuid='query-1',
        launcher_type=None,
        launcher_id=None,
        variables={},
    )
    if run_id is not None:
        query._agent_run_session = {'run_id': run_id}
    return query


def _build_manager(
    *,
    native: _FakeToolLoader | None = None,
    plugin: _FakeToolLoader | None = None,
    mcp: _FakeToolLoader | None = None,
    skill: _FakeToolLoader | None = None,
    platform: _FakeToolLoader | None = None,
    include_platform: bool = True,
    sandbox_available: bool = True,
    with_monitoring: bool = True,
    with_telemetry: bool = True,
) -> SimpleNamespace:
    sender = _RecordingTelemetrySender()
    counters = telemetry_execution.ExecutionCounters(sender) if with_telemetry else None
    monitoring = _RecordingMonitoringService() if with_monitoring else None
    connector = _RecordingPluginConnector()

    async def check_sandbox(_context: Any) -> bool:
        return sandbox_available

    app = SimpleNamespace(
        logger=logging.getLogger('tests.unit_tests.provider.test_tool_manager'),
        monitoring_service=monitoring,
        telemetry=SimpleNamespace(execution=counters) if counters is not None else None,
        plugin_connector=connector,
        box_service=SimpleNamespace(is_workspace_sandbox_available=check_sandbox),
    )
    manager = ToolManager(app)
    manager.native_tool_loader = native or _FakeToolLoader('native')
    manager.plugin_tool_loader = plugin or _FakeToolLoader('plugin')
    manager.mcp_tool_loader = mcp or _FakeToolLoader('mcp')
    manager.skill_tool_loader = skill or _FakeToolLoader('skill')
    if include_platform:
        manager.platform_tool_loader = platform or _FakeToolLoader('platform')
    return SimpleNamespace(
        manager=manager,
        app=app,
        counters=counters,
        monitoring=monitoring,
        connector=connector,
        native=manager.native_tool_loader,
        plugin=manager.plugin_tool_loader,
        mcp=manager.mcp_tool_loader,
        skill=manager.skill_tool_loader,
        platform=getattr(manager, 'platform_tool_loader', None),
    )


def _tool_nodes(counters: telemetry_execution.ExecutionCounters) -> list[dict[str, Any]]:
    return [record for record in counters.records if record['event_type'] == 'execution_node']


@pytest.mark.asyncio
async def test_generate_tools_for_openai_emits_complete_function_schemas_and_empty_list():
    env = _build_manager(with_monitoring=False, with_telemetry=False)
    tools = [
        _llm_tool(
            'get_weather',
            description='Get current weather for a location',
            parameters={
                'type': 'object',
                'properties': {'location': {'type': 'string', 'description': 'City name'}},
                'required': ['location'],
            },
        ),
        _llm_tool(
            'calculate',
            description='Perform a calculation',
            parameters={
                'type': 'object',
                'properties': {'expression': {'type': 'string', 'description': 'Math expression'}},
                'required': ['expression'],
            },
        ),
    ]

    assert await env.manager.generate_tools_for_openai([]) == []
    assert await env.manager.generate_tools_for_openai(tools) == [
        {
            'type': 'function',
            'function': {
                'name': 'get_weather',
                'description': 'Get current weather for a location',
                'parameters': {
                    'type': 'object',
                    'properties': {'location': {'type': 'string', 'description': 'City name'}},
                    'required': ['location'],
                },
            },
        },
        {
            'type': 'function',
            'function': {
                'name': 'calculate',
                'description': 'Perform a calculation',
                'parameters': {
                    'type': 'object',
                    'properties': {'expression': {'type': 'string', 'description': 'Math expression'}},
                    'required': ['expression'],
                },
            },
        },
    ]


@pytest.mark.asyncio
async def test_unbound_dispatch_follows_loader_precedence_binds_workspace_and_rejects_missing():
    env = _build_manager(
        native=_FakeToolLoader('native', [_ToolSpec(_llm_tool('shared'), source='builtin', result='native_result')]),
        plugin=_FakeToolLoader(
            'plugin',
            [
                _ToolSpec(_llm_tool('shared'), source='plugin', source_id='org/p1', result='plugin_shared'),
                _ToolSpec(_llm_tool('plugin_or_mcp'), source='plugin', source_id='org/p1', result='plugin_result'),
            ],
        ),
        mcp=_FakeToolLoader(
            'mcp',
            [
                _ToolSpec(_llm_tool('plugin_or_mcp'), source='mcp', source_id='docs', result='mcp_shadowed'),
                _ToolSpec(_llm_tool('mcp_only'), source='mcp', source_id='docs', result='mcp_result'),
            ],
        ),
        skill=_FakeToolLoader(
            'skill',
            [_ToolSpec(_llm_tool('activate'), source='skill', result='skill_result')],
        ),
    )
    query = _make_query()

    assert await env.manager.execute_func_call('shared', {'k': 1}, query) == 'native_result'
    assert await env.manager.execute_func_call('plugin_or_mcp', {'k': 2}, query) == 'plugin_result'
    assert await env.manager.execute_func_call('mcp_only', {'k': 3}, query) == 'mcp_result'
    assert await env.manager.execute_func_call('activate', {'skill_name': 'demo'}, query) == 'skill_result'
    assert query.variables['_skill_execution_available'] is True

    assert env.native.invocations == [('shared', {'k': 1}, None)]
    assert env.plugin.invocations == [('plugin_or_mcp', {'k': 2}, None)]
    assert env.mcp.invocations == [('mcp_only', {'k': 3}, None)]
    assert env.skill.invocations == [('activate', {'skill_name': 'demo'}, None)]
    assert len(env.connector.bound_contexts) == 4
    assert all(
        (ctx.instance_uuid, ctx.workspace_uuid, ctx.placement_generation)
        == (_CONTEXT.instance_uuid, _CONTEXT.workspace_uuid, _CONTEXT.placement_generation)
        for ctx in env.connector.bound_contexts
    )

    with pytest.raises(ToolNotFoundError, match='Tool not found: unknown_tool'):
        await env.manager.execute_func_call('unknown_tool', {}, query)


@pytest.mark.asyncio
async def test_sandbox_unavailable_returns_structured_error_for_unbound_sandbox_tools():
    env = _build_manager(
        native=_FakeToolLoader(
            'native',
            [_ToolSpec(_llm_tool('exec'), source='builtin', result='should_not_run')],
            recognized_names={'exec'},
        ),
        skill=_FakeToolLoader(
            'skill',
            [
                _ToolSpec(_llm_tool('activate'), source='skill', result='activated'),
                _ToolSpec(_llm_tool('register_skill'), source='skill', result='should_not_run'),
            ],
            sandbox_names={'register_skill'},
        ),
        sandbox_available=False,
    )
    query = _make_query()

    native_res = await env.manager.execute_func_call('exec', {'command': 'id'}, query)
    skill_sandbox_res = await env.manager.execute_func_call('register_skill', {}, query)
    skill_read_res = await env.manager.execute_func_call('activate', {}, query)

    assert native_res['ok'] is False and native_res['code'] == 'sandbox_unavailable' and native_res['tool'] == 'exec'
    assert (
        skill_sandbox_res['ok'] is False
        and skill_sandbox_res['code'] == 'sandbox_unavailable'
        and skill_sandbox_res['tool'] == 'register_skill'
    )
    assert skill_read_res == 'activated'
    assert query.variables['_skill_execution_available'] is False
    assert env.native.invocations == []


@pytest.mark.asyncio
async def test_frozen_source_ref_routes_explicit_source_disambiguates_plugins_and_reads_platform_detail():
    platform_tool = _llm_tool(
        'event_reply',
        human_desc='Reply',
        description='Reply to the event',
        parameters={'type': 'object'},
    )
    env = _build_manager(
        plugin=_FakeToolLoader(
            'plugin',
            [
                _ToolSpec(_llm_tool('shared_tool'), source='plugin', source_id='other/plugin', result='wrong_plugin'),
                _ToolSpec(
                    _llm_tool('shared_tool'), source='plugin', source_id='authorized/plugin', result='right_plugin'
                ),
            ],
        ),
        mcp=_FakeToolLoader(
            'mcp',
            [_ToolSpec(_llm_tool('shared_tool'), source='mcp', source_id='bound-mcp', result='mcp_result')],
        ),
        platform=_FakeToolLoader(
            'platform',
            [_ToolSpec(platform_tool, source='platform', source_id='event_reply', result={'ok': True})],
        ),
    )
    query = _make_query()

    assert (
        await env.manager.execute_func_call(
            'shared_tool',
            {'value': 1},
            query,
            source_ref={'source': 'mcp', 'source_id': 'bound-mcp'},
        )
        == 'mcp_result'
    )
    assert env.mcp.invocations == [('shared_tool', {'value': 1}, 'bound-mcp')]
    assert env.plugin.invocations == []

    assert (
        await env.manager.execute_func_call(
            'shared_tool',
            {},
            query,
            source_ref={'source': 'plugin', 'source_id': 'authorized/plugin'},
        )
        == 'right_plugin'
    )
    assert env.plugin.invocations == [('shared_tool', {}, 'authorized/plugin')]

    with pytest.raises(ToolNotFoundError):
        await env.manager.execute_func_call(
            'shared_tool',
            {},
            query,
            source_ref={'source': 'plugin', 'source_id': None},
        )
    with pytest.raises(ToolNotFoundError):
        await env.manager.execute_func_call(
            'shared_tool',
            {},
            query,
            source_ref={'source': 'plugin', 'source_id': 'uninstalled/plugin'},
        )
    assert env.plugin.invocations == [('shared_tool', {}, 'authorized/plugin')]

    assert await env.manager.execute_func_call(
        'event_reply',
        {'text': 'hello'},
        query,
        source_ref={'source': 'platform', 'source_id': 'event_reply'},
    ) == {'ok': True}
    assert await env.manager.get_tool_detail(
        _CONTEXT,
        'event_reply',
        source_ref={'source': 'platform', 'source_id': 'event_reply'},
    ) == {
        'name': 'event_reply',
        'description': 'Reply to the event',
        'human_desc': 'Reply',
        'parameters': {'type': 'object'},
    }
    assert await env.manager.get_tool_schema(
        _CONTEXT,
        'event_reply',
        source_ref={'source': 'platform', 'source_id': 'event_reply'},
    ) == ('Reply to the event', {'type': 'object'})


@pytest.mark.asyncio
async def test_bind_query_tool_sources_dispatches_frozen_source_and_blocks_unavailable_sandbox():
    env = _build_manager(
        native=_FakeToolLoader('native', [_ToolSpec(_llm_tool('exec'), source='builtin', result='native_ok')]),
        plugin=_FakeToolLoader(
            'plugin',
            [_ToolSpec(_llm_tool('shared'), source='plugin', source_id='org/p1', result='plugin_ok')],
        ),
        mcp=_FakeToolLoader(
            'mcp',
            [_ToolSpec(_llm_tool('shared'), source='mcp', source_id='docs-mcp', result='mcp_ok')],
        ),
        sandbox_available=False,
    )
    query = _make_query()
    ToolManager.bind_query_tool_sources(
        query,
        [
            {'name': 'shared', 'source': 'mcp', 'source_id': 'docs-mcp'},
            {'name': 'exec', 'source': 'native', 'source_id': None},
        ],
    )

    assert await env.manager.execute_func_call('shared', {'q': 'hi'}, query) == 'mcp_ok'
    assert env.mcp.invocations == [('shared', {'q': 'hi'}, 'docs-mcp')]
    assert env.plugin.invocations == []

    with pytest.raises(ToolNotFoundError):
        await env.manager.execute_func_call('exec', {'command': 'ls'}, query)


@pytest.mark.asyncio
async def test_resolved_tool_catalog_hides_ambiguous_names_dedups_identical_sources_and_gates_sandbox(caplog):
    env = _build_manager(
        native=_FakeToolLoader('native', [_ToolSpec(_llm_tool('exec'), source='builtin')]),
        plugin=_FakeToolLoader(
            'plugin',
            [
                _ToolSpec(_llm_tool('dup_plugin'), source='plugin', source_id='org/a'),
                _ToolSpec(_llm_tool('dup_plugin'), source='plugin', source_id='org/b'),
                _ToolSpec(_llm_tool('cross_collide'), source='plugin', source_id='org/a'),
                _ToolSpec(_llm_tool('same_plugin'), source='plugin', source_id='org/a'),
                _ToolSpec(_llm_tool('same_plugin'), source='plugin', source_id='org/a'),
            ],
        ),
        mcp=_FakeToolLoader(
            'mcp',
            [
                _ToolSpec(_llm_tool('dup_mcp'), source='mcp', source_id='srv-a'),
                _ToolSpec(_llm_tool('dup_mcp'), source='mcp', source_id='srv-b'),
                _ToolSpec(_llm_tool('cross_collide'), source='mcp', source_id='srv-a'),
                _ToolSpec(_llm_tool('unique_mcp'), source='mcp', source_id='srv-a'),
            ],
        ),
        sandbox_available=False,
    )

    with caplog.at_level(logging.WARNING, logger=env.app.logger.name):
        resolved = await env.manager.get_resolved_tool_catalog(_CONTEXT, include_skill_authoring=False)

    assert [item['name'] for item in resolved] == ['same_plugin', 'unique_mcp']
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 3
    assert all(any(name in msg for msg in warnings) for name in ('dup_plugin', 'dup_mcp', 'cross_collide'))


@pytest.mark.asyncio
async def test_execute_traces_cross_task_run_and_records_monitoring_success():
    env = _build_manager(
        native=_FakeToolLoader('native', [_ToolSpec(_llm_tool('exec'), source='builtin', result='sandbox output')]),
    )
    query = _make_query(run_id='exec-tool', bot_uuid='bot-1')
    binding = telemetry_execution.bind_trace(env.app, 'exec-tool')
    try:
        with telemetry_trace.stage_scope() as lane:
            foreign = contextvars.Context()
            task = asyncio.get_running_loop().create_task(
                env.manager.execute_func_call('exec', {'command': 'ls'}, query),
                context=foreign,
            )
            assert await task == 'sandbox output'
    finally:
        telemetry_trace.unbind_root(binding)

    (node,) = _tool_nodes(env.counters)
    assert node['family'] == 'tool'
    assert node['operation'] == 'exec'
    assert node['adapter'] == 'native'
    assert node['outcome'] == 'success'
    assert node['parent_node_id'] == lane
    assert binding.state.features == {'tool_calls': {'native': 1}}
    (mon,) = env.monitoring.records
    assert mon['tool_name'] == 'exec'
    assert mon['tool_source'] == 'native'
    assert mon['status'] == 'success'
    assert mon['bot_id'] == 'bot-1'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('source', 'status', 'code', 'expected_outcome', 'expected_reason', 'expected_mon_status'),
    [
        ('native', 'completed', 137, 'failed', 'sandbox_tool_failed exit_code=137', 'error'),
        ('native', 'timed_out', None, 'timeout', 'sandbox_timeout', 'error'),
        ('plugin', 'completed', 137, 'success', '', 'success'),
    ],
)
async def test_execute_classifies_sandbox_result_outcomes_without_leaking_stderr(
    source,
    status,
    code,
    expected_outcome,
    expected_reason,
    expected_mon_status,
):
    payload = {'ok': False, 'status': status, 'exit_code': code, 'stderr': 'private-output'}
    if source == 'native':
        env = _build_manager(
            native=_FakeToolLoader('native', [_ToolSpec(_llm_tool('exec'), source='builtin', result=payload)]),
        )
        source_ref = {'source': 'native', 'source_id': None}
    else:
        env = _build_manager(
            plugin=_FakeToolLoader(
                'plugin',
                [_ToolSpec(_llm_tool('exec'), source='plugin', source_id='org/p1', result=payload)],
            ),
        )
        source_ref = {'source': 'plugin', 'source_id': 'org/p1'}

    binding = telemetry_execution.bind_trace(env.app, 'sandbox-result')
    try:
        result = await env.manager.execute_func_call('exec', {}, _make_query(), source_ref=source_ref)
    finally:
        telemetry_trace.unbind_root(binding)

    assert result == payload
    (node,) = _tool_nodes(env.counters)
    assert node['outcome'] == expected_outcome
    assert node.get('error', '') == expected_reason
    assert 'private-output' not in str(node)
    (mon,) = env.monitoring.records
    assert mon['status'] == expected_mon_status
    assert (mon['error_message'] or '') == expected_reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('exc', 'expected_outcome', 'expected_error'),
    [
        (RuntimeError('server unreachable'), 'failed', 'server unreachable'),
        (TimeoutError('deadline exceeded'), 'timeout', 'deadline exceeded'),
        (asyncio.CancelledError(), 'cancelled', 'cancelled'),
        (
            ToolExecutionDeniedError('langbot_mcp_read_resource', 'MCP resource agent reads are disabled'),
            'failed',
            'MCP resource agent reads are disabled',
        ),
    ],
)
async def test_execute_traces_and_monitors_raised_tool_failures(exc, expected_outcome, expected_error):
    env = _build_manager(
        mcp=_FakeToolLoader(
            'mcp',
            [_ToolSpec(_llm_tool('langbot_mcp_read_resource'), source='mcp', source_id=None, error=exc)],
        ),
    )
    query = _make_query(bot_uuid='bot-1')
    binding = telemetry_execution.bind_trace(env.app, 'exec-tool-failed')
    try:
        with pytest.raises(type(exc)):
            await env.manager.execute_func_call(
                'langbot_mcp_read_resource',
                {'server_name': 'docs'},
                query,
                source_ref={'source': 'mcp', 'source_id': None},
            )
    finally:
        telemetry_trace.unbind_root(binding)

    (node,) = _tool_nodes(env.counters)
    assert node['family'] == 'tool'
    assert node['adapter'] == 'mcp'
    assert node['outcome'] == expected_outcome
    assert expected_error in node['error']
    assert binding.state.features == {'tool_calls': {'mcp': 1}}
    (mon,) = env.monitoring.records
    assert mon['status'] == 'error'
    assert mon['tool_source'] == 'mcp'
    assert expected_error in (mon['error_message'] or '')


@pytest.mark.asyncio
async def test_shutdown_closes_all_loaders_with_and_without_platform_loader():
    env_full = _build_manager(include_platform=True)
    await env_full.manager.shutdown()
    assert (
        env_full.native.shutdown_count,
        env_full.plugin.shutdown_count,
        env_full.mcp.shutdown_count,
        env_full.skill.shutdown_count,
        env_full.platform.shutdown_count,
    ) == (1, 1, 1, 1, 1)

    env_without_platform = _build_manager(include_platform=False)
    await env_without_platform.manager.shutdown()
    assert (
        env_without_platform.native.shutdown_count,
        env_without_platform.plugin.shutdown_count,
        env_without_platform.mcp.shutdown_count,
        env_without_platform.skill.shutdown_count,
    ) == (1, 1, 1, 1)
