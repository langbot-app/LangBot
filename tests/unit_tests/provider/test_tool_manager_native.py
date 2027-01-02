from __future__ import annotations

import base64
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import langbot_plugin.api.entities.builtin.resource.tool as resource_tool

from langbot.pkg.agent.runner.run_context import run_context
from tests.utils.box import BOX_CONTEXT as _CONTEXT, bind_run, make_binding, make_query as _make_query
from langbot.pkg.provider.tools.loaders.native import NativeToolLoader
from langbot_plugin.box import file_operations
from langbot_plugin.box.file_rpc import operation_result
from langbot_plugin.box.models import BoxExecutionResult, BoxExecutionStatus
from langbot.pkg.provider.tools.toolmgr import ToolManager
from tests.unit_tests.provider.box_files import mounted_loader


class StubLoader:
    def __init__(
        self,
        tools: list[resource_tool.LLMTool] | None = None,
        invoke_result=None,
        catalog_source: str = 'mcp',
        catalog_source_name: str = 'fixture-server',
    ):
        self._tools = tools or []
        self._invoke_result = invoke_result
        self._catalog_source = catalog_source
        self._catalog_source_name = catalog_source_name

    async def get_tools(self, *_args, **_kwargs):
        return self._tools

    async def get_tool_catalog(self, *_args, **_kwargs):
        return [
            {
                'name': tool.name,
                'description': tool.description,
                'human_desc': tool.human_desc,
                'parameters': tool.parameters,
                'source': self._catalog_source,
                'source_name': self._catalog_source_name,
                'source_id': self._catalog_source_name,
            }
            for tool in self._tools
        ]

    async def get_tool(self, name: str, **_kwargs):
        return next((tool for tool in self._tools if tool.name == name), None)

    async def has_tool(self, *args, **_kwargs) -> bool:
        name = args[-1]
        return any(tool.name == name for tool in self._tools)

    def recognizes_tool(self, name: str) -> bool:
        return any(tool.name == name for tool in self._tools)

    @staticmethod
    def is_sandbox_tool(name: str) -> bool:
        return name == 'register_skill'

    async def invoke_tool(self, name: str, parameters: dict, query):
        return self._invoke_result(name, parameters, query) if callable(self._invoke_result) else self._invoke_result

    async def shutdown(self):
        return None


def make_tool(name: str) -> resource_tool.LLMTool:
    return resource_tool.LLMTool(
        name=name,
        human_desc=name,
        description=name,
        parameters={'type': 'object', 'properties': {}},
        func=lambda parameters: parameters,
    )


@pytest.mark.asyncio
async def test_tool_manager_omits_skill_authoring_tools_by_default():
    manager = ToolManager(SimpleNamespace())
    manager.native_tool_loader = StubLoader([make_tool('exec')])
    manager.skill_tool_loader = StubLoader([make_tool('activate')])
    manager.plugin_tool_loader = StubLoader([make_tool('plugin_tool')])
    manager.mcp_tool_loader = StubLoader([make_tool('mcp_tool')])

    tools = await manager.get_all_tools(_CONTEXT)

    assert [tool.name for tool in tools] == ['exec', 'plugin_tool', 'mcp_tool']


@pytest.mark.asyncio
async def test_tool_manager_includes_skill_authoring_tools_when_requested():
    manager = ToolManager(SimpleNamespace())
    manager.native_tool_loader = StubLoader([make_tool('exec')])
    manager.skill_tool_loader = StubLoader([make_tool('activate')])
    manager.plugin_tool_loader = StubLoader([make_tool('plugin_tool')])
    manager.mcp_tool_loader = StubLoader([make_tool('mcp_tool')])

    tools = await manager.get_all_tools(_CONTEXT, include_skill_authoring=True)

    assert [tool.name for tool in tools] == ['exec', 'activate', 'plugin_tool', 'mcp_tool']


@pytest.mark.asyncio
async def test_tool_manager_catalog_labels_tool_sources():
    manager = ToolManager(SimpleNamespace())
    manager.native_tool_loader = StubLoader([make_tool('exec')])
    manager.skill_tool_loader = StubLoader([make_tool('activate')])
    manager.plugin_tool_loader = StubLoader(
        [make_tool('plugin_tool')],
        catalog_source='plugin',
        catalog_source_name='fixture-plugin',
    )
    manager.mcp_tool_loader = StubLoader([make_tool('mcp_tool')])

    catalog = await manager.get_tool_catalog(_CONTEXT, include_skill_authoring=True)

    assert [(item['name'], item['source'], item['source_name']) for item in catalog] == [
        ('exec', 'builtin', 'LangBot'),
        ('activate', 'skill', 'LangBot'),
        ('plugin_tool', 'plugin', 'fixture-plugin'),
        ('mcp_tool', 'mcp', 'fixture-server'),
    ]


@pytest.mark.asyncio
async def test_tool_manager_routes_native_tool_calls():
    app = SimpleNamespace()
    manager = ToolManager(app)
    manager.native_tool_loader = StubLoader([make_tool('exec')], invoke_result={'backend': 'fake'})
    manager.skill_tool_loader = StubLoader([make_tool('activate')])
    manager.plugin_tool_loader = StubLoader([make_tool('plugin_tool')])
    manager.mcp_tool_loader = StubLoader([make_tool('mcp_tool')])

    query = SimpleNamespace(
        _execution_context=_CONTEXT,
        bot_uuid=None,
        pipeline_uuid=None,
        query_uuid=None,
    )
    result = await manager.execute_func_call('exec', {'command': 'pwd'}, query=query)

    assert result == {'backend': 'fake'}


@pytest.mark.asyncio
async def test_tool_manager_keeps_read_only_skill_tools_without_workspace_entitlement():
    box_service = SimpleNamespace(is_workspace_sandbox_available=AsyncMock(return_value=False))
    manager = ToolManager(SimpleNamespace(box_service=box_service))
    manager.native_tool_loader = StubLoader([make_tool('exec')])
    manager.skill_tool_loader = StubLoader([make_tool('activate')])
    manager.plugin_tool_loader = StubLoader([make_tool('plugin_tool')])
    manager.mcp_tool_loader = StubLoader([make_tool('mcp_tool')])

    tools = await manager.get_all_tools(_CONTEXT, include_skill_authoring=True)
    catalog = await manager.get_tool_catalog(_CONTEXT, include_skill_authoring=True)

    assert [tool.name for tool in tools] == ['activate', 'plugin_tool', 'mcp_tool']
    assert [item['name'] for item in catalog] == ['activate', 'plugin_tool', 'mcp_tool']
    assert box_service.is_workspace_sandbox_available.await_count == 2


@pytest.mark.asyncio
async def test_tool_manager_rechecks_workspace_entitlement_before_native_invocation():
    box_service = SimpleNamespace(is_workspace_sandbox_available=AsyncMock(return_value=False))
    manager = ToolManager(SimpleNamespace(box_service=box_service))
    manager.native_tool_loader = StubLoader([make_tool('exec')], invoke_result={'unexpected': True})
    manager.skill_tool_loader = StubLoader([])
    manager.plugin_tool_loader = StubLoader([])
    manager.mcp_tool_loader = StubLoader([])
    query = SimpleNamespace(
        _execution_context=_CONTEXT,
        bot_uuid=None,
        pipeline_uuid=None,
        query_uuid=None,
    )

    result = await manager.execute_func_call('exec', {'command': 'pwd'}, query=query)

    assert result['code'] == 'sandbox_unavailable'
    assert result['tool'] == 'exec'
    box_service.is_workspace_sandbox_available.assert_awaited_once_with(_CONTEXT)


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [True, False, None])
async def test_box_warning_distinguishes_disabled_from_unavailable(enabled):
    service = SimpleNamespace(enabled=enabled, available=False)
    logger = Mock()
    loader = NativeToolLoader(SimpleNamespace(box_service=service, logger=logger))
    await loader.initialize()
    assert logger.warning.call_count == int(enabled is not False)
    assert logger.info.call_count == int(enabled is False)
    assert await loader.get_tools() == []


@pytest.mark.asyncio
async def test_native_tool_loader_hides_tools_when_box_unavailable():
    loader = NativeToolLoader(SimpleNamespace(box_service=SimpleNamespace(available=False)))

    assert await loader.get_tools() == []
    for tool_name in ('exec', 'read', 'write', 'edit', 'glob', 'grep'):
        assert await loader.has_tool(tool_name) is False


@pytest.mark.asyncio
async def test_native_tool_loader_exposes_all_tools_when_box_available():
    box_service = SimpleNamespace(
        available=True,
        get_backend_status=AsyncMock(return_value={'backend': {'available': True}}),
    )
    loader = NativeToolLoader(SimpleNamespace(box_service=box_service, logger=Mock()))
    await loader.initialize()

    tools = await loader.get_tools()

    assert [tool.name for tool in tools] == ['exec', 'read', 'write', 'edit', 'glob', 'grep']
    for tool_name in ('exec', 'read', 'write', 'edit', 'glob', 'grep'):
        assert await loader.has_tool(tool_name) is True


@pytest.mark.asyncio
async def test_native_tool_loader_refreshes_after_box_recovers():
    box_service = SimpleNamespace(
        available=False,
        get_backend_status=AsyncMock(return_value={'backend': {'available': True}}),
    )
    loader = NativeToolLoader(SimpleNamespace(box_service=box_service, logger=Mock()))
    await loader.initialize()
    assert await loader.get_tools() == []

    box_service.available = True

    assert [tool.name for tool in await loader.get_tools()] == ['exec', 'read', 'write', 'edit', 'glob', 'grep']


@pytest.mark.asyncio
async def test_native_tool_loader_rechecks_admission_at_the_final_invoke_boundary():
    box_service = SimpleNamespace(
        available=True,
        require_workspace_sandbox=AsyncMock(side_effect=RuntimeError('entitlement expired')),
    )
    loader = NativeToolLoader(SimpleNamespace(box_service=box_service, logger=Mock()))
    query = SimpleNamespace(
        _execution_context=_CONTEXT,
        bot_uuid=None,
        pipeline_uuid=None,
        query_uuid=None,
    )

    bind_run(run_context(query), make_binding('run', 'box', {}, 'run'))
    with pytest.raises(RuntimeError, match='entitlement expired'):
        await loader.invoke_tool('read', {'path': '/workspace/private.txt'}, query)

    box_service.require_workspace_sandbox.assert_awaited_once_with(_CONTEXT)


# ── read/write/edit file tool tests ─────────────────────────────


async def test_write_read_and_list_keep_logical_paths_under_a_nested_mount(tmp_path):
    root = tmp_path / 'workspace' / 'sample files'
    root.mkdir(parents=True)
    loader = mounted_loader(root)
    turn = _make_query()
    for relative, content in [
        ('hello.txt', 'first version'),
        ('hello.txt', 'saved at /workspace/hello.txt'),
        ('sub/deep/file.txt', 'nested file'),
    ]:
        location = f'/workspace/{relative}'
        result = await loader.invoke_tool('write', {'path': location, 'content': content}, turn)
        assert result['ok'] is True
        assert (root / relative).read_text(encoding='utf-8') == content
        read = await loader.invoke_tool('read', {'path': location}, turn)
        assert read['ok'] is True and read['content'] == content

    listing = await loader.invoke_tool('read', {'path': '/workspace'}, turn)
    assert listing['ok'] is True and listing['is_directory'] is True
    assert 'hello.txt' in listing['content'] and 'sub' in listing['content']
    missing = await loader.invoke_tool('read', {'path': '/workspace/no_such.txt'}, turn)
    assert missing['ok'] is False and 'not found' in missing['error'].lower()


@pytest.mark.asyncio
async def test_read_binary_file_as_base64_chunk(tmp_path):
    loader = mounted_loader(tmp_path)
    with open(os.path.join(tmp_path, 'blob.bin'), 'wb') as f:
        f.write(b'\x00\x01\x02\x03\x04')

    result = await loader.invoke_tool(
        'read',
        {
            'path': '/workspace/blob.bin',
            'encoding': 'base64',
            'byte_offset': 1,
            'max_bytes': 2,
        },
        _make_query(),
    )

    assert result['ok'] is True
    assert result['content'] == base64.b64encode(b'\x01\x02').decode('ascii')
    assert result['encoding'] == 'base64'
    assert result['byte_offset'] == 1
    assert result['length'] == 2
    assert result['size_bytes'] == 5
    assert result['has_more'] is True
    assert result['next_byte_offset'] == 3


async def test_write_schema_scopes_encoding_and_mode_to_non_skill_paths(tmp_path):
    loader = mounted_loader(tmp_path)
    tools = {tool.name: tool for tool in await loader.get_tools()}
    properties = tools['write'].parameters['properties']

    for key, default, alternative in [('encoding', 'text', 'base64'), ('mode', 'overwrite', 'append')]:
        option = properties[key]
        assert option['default'] == default
        assert {default, alternative} <= set(option['enum'])
        assert 'outside /workspace/.skills/' in option['description']


@pytest.mark.asyncio
@pytest.mark.parametrize('encoding', ['text', 'base64'])
@pytest.mark.parametrize('mode', ['overwrite', 'append'])
async def test_write_non_skill_path_honors_encoding_and_mode(tmp_path, encoding, mode):
    loader = mounted_loader(tmp_path)
    target = tmp_path / 'blob.bin'
    original = b'existing:'
    target.write_bytes(original)
    payload = b'hello' if encoding == 'text' else b'\x00\xff'
    content = payload.decode('ascii') if encoding == 'text' else base64.b64encode(payload).decode('ascii')

    result = await loader.invoke_tool(
        'write',
        {'path': '/workspace/blob.bin', 'content': content, 'encoding': encoding, 'mode': mode},
        _make_query(),
    )

    assert result['ok'] is True
    assert target.read_bytes() == (original + payload if mode == 'append' else payload)


@pytest.mark.asyncio
async def test_write_base64_rejects_invalid_content(tmp_path):
    loader = mounted_loader(tmp_path)

    result = await loader.invoke_tool(
        'write',
        {'path': '/workspace/blob.bin', 'content': 'not base64!', 'encoding': 'base64'},
        _make_query(),
    )

    assert result['ok'] is False
    assert 'invalid base64' in result['error']
    assert not os.path.exists(os.path.join(tmp_path, 'blob.bin'))


@pytest.mark.asyncio
async def test_edit_replaces_unique_string(tmp_path):
    loader = mounted_loader(tmp_path)
    with open(os.path.join(tmp_path, 'code.py'), 'w') as f:
        f.write('def foo():\n    return 1\n')

    result = await loader.invoke_tool(
        'edit',
        {'path': '/workspace/code.py', 'old_string': 'return 1', 'new_string': 'return 42'},
        _make_query(),
    )

    assert result['ok'] is True
    with open(os.path.join(tmp_path, 'code.py')) as f:
        assert f.read() == 'def foo():\n    return 42\n'


@pytest.mark.asyncio
async def test_edit_rejects_ambiguous_match(tmp_path):
    loader = mounted_loader(tmp_path)
    with open(os.path.join(tmp_path, 'dup.txt'), 'w') as f:
        f.write('aaa\naaa\n')

    result = await loader.invoke_tool(
        'edit',
        {'path': '/workspace/dup.txt', 'old_string': 'aaa', 'new_string': 'bbb'},
        _make_query(),
    )

    assert result['ok'] is False
    assert '2' in result['error']


@pytest.mark.asyncio
async def test_edit_rejects_missing_string(tmp_path):
    loader = mounted_loader(tmp_path)
    with open(os.path.join(tmp_path, 'x.txt'), 'w') as f:
        f.write('hello')

    result = await loader.invoke_tool(
        'edit',
        {'path': '/workspace/x.txt', 'old_string': 'nope', 'new_string': 'yes'},
        _make_query(),
    )

    assert result['ok'] is False
    assert 'not found' in result['error'].lower()


@pytest.mark.asyncio
async def test_edit_rejects_oversized_host_file(tmp_path, monkeypatch):
    loader = mounted_loader(tmp_path)
    with open(os.path.join(tmp_path, 'large.txt'), 'wb') as f:
        f.write(b'12345')
    monkeypatch.setattr(file_operations, 'EDIT_MAX_BYTES', 4)

    result = await loader.invoke_tool(
        'edit',
        {'path': '/workspace/large.txt', 'old_string': '1', 'new_string': 'x'},
        _make_query(),
    )

    assert result['ok'] is False
    assert 'edit limit' in result['error']


@pytest.mark.asyncio
async def test_path_escape_blocked(tmp_path):
    loader = mounted_loader(tmp_path)

    with pytest.raises(ValueError, match='escapes'):
        await loader.invoke_tool('read', {'path': '/workspace/../../etc/passwd'}, _make_query())


@pytest.mark.asyncio
@pytest.mark.parametrize('status, code', [('timed_out', None), ('completed', 7)])
async def test_workspace_file_tools_keep_box_failure_details(status, code):
    from langbot.pkg.box.service import BoxService
    from tests.utils.box import make_app

    box = BoxService(make_app(Mock()))
    box._execute_spec_payload_result = AsyncMock(
        return_value=BoxExecutionResult(
            session_id='box',
            backend_name='test',
            status=BoxExecutionStatus(status),
            exit_code=code,
            stderr='diagnostic',
            duration_ms=1,
        )
    )
    transport = SimpleNamespace(execute_file_operation=box.execute_file_operation)
    loader = NativeToolLoader(SimpleNamespace(box_service=transport, logger=logging.getLogger(__name__)))
    result = await loader.invoke_tool('read', {'path': '/workspace/file.txt'}, _make_query())
    assert result == {'ok': False, 'error': 'diagnostic', 'status': status, 'exit_code': code}


@pytest.mark.asyncio
async def test_box_workspace_edit_bounds_replacement_before_overwriting(tmp_path, monkeypatch):
    loader = mounted_loader(tmp_path)
    (tmp_path / 'file.txt').write_text('old')
    monkeypatch.setattr(file_operations, 'EDIT_MAX_BYTES', 4)
    result = await loader.invoke_tool(
        'edit',
        {
            'path': '/workspace/file.txt',
            'old_string': 'old',
            'new_string': '世界',
        },
        _make_query(),
    )
    assert not result['ok'] and 'limit' in result['error']
    assert (tmp_path / 'file.txt').read_text() == 'old'


@pytest.mark.asyncio
async def test_box_availability_helper_handles_unavailable_and_errors():
    from langbot.pkg.provider.tools.loaders.availability import is_box_backend_available

    assert await is_box_backend_available(SimpleNamespace()) is False
    assert await is_box_backend_available(SimpleNamespace(box_service=SimpleNamespace(available=False))) is False

    unavailable_backend = SimpleNamespace(
        available=True,
        get_backend_status=AsyncMock(return_value={'backend': {'available': False}}),
    )
    assert await is_box_backend_available(SimpleNamespace(box_service=unavailable_backend)) is False

    failing_backend = SimpleNamespace(
        available=True,
        get_backend_status=AsyncMock(side_effect=RuntimeError('box unavailable')),
    )
    assert await is_box_backend_available(SimpleNamespace(box_service=failing_backend)) is False


@pytest.mark.asyncio
async def test_read_file_supports_offset_limit_and_truncation_metadata(tmp_path):
    loader = mounted_loader(tmp_path)
    with open(os.path.join(tmp_path, 'lines.txt'), 'w', encoding='utf-8') as f:
        f.write('one\ntwo\nthree\nfour\n')

    result = await loader.invoke_tool(
        'read',
        {'path': '/workspace/lines.txt', 'offset': 2, 'limit': 2},
        _make_query(),
    )

    assert result == {
        'ok': True,
        'content': 'two\nthree',
        'truncated': True,
        'truncated_by': 'lines',
        'start_line': 2,
        'end_line': 3,
        'next_offset': 4,
        'max_lines': 2,
        'max_bytes': file_operations.READ_MAX_BYTES,
    }


@pytest.mark.asyncio
async def test_read_file_handles_line_larger_than_byte_limit(tmp_path):
    loader = mounted_loader(tmp_path)
    with open(os.path.join(tmp_path, 'long-line.txt'), 'w', encoding='utf-8') as f:
        f.write('abcdef\n')

    result = await loader.invoke_tool(
        'read',
        {'path': '/workspace/long-line.txt', 'max_bytes': 3},
        _make_query(),
    )

    assert result['ok'] is True
    assert result['truncated'] is True
    assert result['truncated_by'] == 'bytes'
    assert result['next_offset'] == 1
    assert 'exceeds the 3B read limit' in result['content']


@pytest.mark.asyncio
async def test_exec_result_is_capped_and_exposes_preview_metadata(tmp_path):
    box_service = SimpleNamespace(
        available=True,
        default_workspace=str(tmp_path),
        execute_tool=AsyncMock(
            return_value={
                'ok': True,
                'stdout': 'a' * 60000,
                'stderr': 'b' * 60000,
                'exit_code': 0,
            }
        ),
    )
    loader = NativeToolLoader(SimpleNamespace(box_service=box_service, logger=Mock()))

    result = await loader.invoke_tool('exec', {'command': 'python -V'}, _make_query())

    assert result['ok'] is True
    assert len(result['stdout'].encode('utf-8')) == 50 * 1024
    assert len(result['stderr'].encode('utf-8')) == 50 * 1024
    assert len(result['preview'].encode('utf-8')) == 50 * 1024
    assert result['stdout_truncated'] is True
    assert result['stderr_truncated'] is True
    assert result['truncated'] is True
    assert result['truncated_by'] == 'bytes'


@pytest.mark.asyncio
async def test_glob_caps_match_count_and_returns_preview(tmp_path):
    loader = mounted_loader(tmp_path)
    for index in range(105):
        with open(os.path.join(tmp_path, f'file-{index:03d}.txt'), 'w', encoding='utf-8') as f:
            f.write(str(index))

    result = await loader.invoke_tool('glob', {'path': '/workspace', 'pattern': '*.txt'}, _make_query())

    assert result['ok'] is True
    assert result['total'] == 105
    assert len(result['matches']) == 100
    assert result['preview'] == '\n'.join(result['matches'])
    assert result['truncated'] is True
    assert result['truncated_by'] == 'matches'


@pytest.mark.asyncio
async def test_glob_caps_directory_walk_in_box(tmp_path, monkeypatch):
    monkeypatch.setattr(file_operations, 'FILE_WALK_MAX_ENTRIES', 10)

    loader = mounted_loader(tmp_path)
    for index in range(12):
        with open(os.path.join(tmp_path, f'file-{index:03d}.txt'), 'w', encoding='utf-8') as f:
            f.write(str(index))

    result = await loader.invoke_tool('glob', {'path': '/workspace', 'pattern': '*.txt'}, _make_query())

    assert result['ok'] is True
    assert result['total'] == 10
    assert result['truncated'] is True
    assert result['truncated_by'] == 'scan'


@pytest.mark.asyncio
async def test_grep_reports_invalid_regex_and_truncates_long_matching_lines(tmp_path):
    loader = mounted_loader(tmp_path)
    with open(os.path.join(tmp_path, 'data.txt'), 'w', encoding='utf-8') as f:
        f.write('needle ' + ('x' * 600) + '\n')

    invalid = await loader.invoke_tool('grep', {'path': '/workspace', 'pattern': '['}, _make_query())
    result = await loader.invoke_tool('grep', {'path': '/workspace', 'pattern': 'needle'}, _make_query())

    assert invalid['ok'] is False
    assert 'Invalid regex' in invalid['error']
    assert result['ok'] is True
    assert result['truncated'] is True
    assert result['truncated_by'] == 'line'
    assert result['matches'][0]['file'] == '/workspace/data.txt'
    assert result['matches'][0]['content'].endswith('... [truncated]')


@pytest.mark.asyncio
async def test_grep_interrupts_catastrophic_regex(tmp_path, monkeypatch):
    monkeypatch.setattr(file_operations, 'GREP_REGEX_TIMEOUT_SECONDS', 0.001)

    loader = mounted_loader(tmp_path)
    with open(os.path.join(tmp_path, 'data.txt'), 'w', encoding='utf-8') as f:
        f.write(('a' * 100_000) + '!')

    result = await loader.invoke_tool(
        'grep',
        {'path': '/workspace', 'pattern': r'(a+)+$'},
        _make_query(),
    )

    assert result == {'ok': False, 'error': 'Regex search timed out'}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'tool,parameters',
    [
        ('read', {'path': '/workspace/probe.txt'}),
        ('write', {'path': '/workspace/probe.txt', 'content': 'ok'}),
        ('edit', {'path': '/workspace/probe.txt', 'old_string': 'ok', 'new_string': 'done'}),
        ('glob', {'path': '/workspace', 'pattern': '*.txt'}),
        ('grep', {'path': '/workspace', 'pattern': 'ok'}),
    ],
)
async def test_standalone_box_files_do_not_require_core_host_workspace(tool, parameters):
    received = []

    async def remote(request, query):
        received.append(request)
        return {'ok': True, 'sentinel': request.op}

    box = SimpleNamespace(available=True, execute_file_operation=remote)
    loader = NativeToolLoader(SimpleNamespace(box_service=box, logger=logging.getLogger(__name__)))
    assert await loader.invoke_tool(tool, parameters, _make_query()) == {'ok': True, 'sentinel': tool}
    [request] = received
    assert request.path == parameters['path']
    assert 'cmd' not in request.model_dump()
    with pytest.raises(ValueError, match='workspace boundary'):
        await loader.invoke_tool(tool, {**parameters, 'path': '/workspace/../outside'}, _make_query())


@pytest.mark.asyncio
@pytest.mark.parametrize('include', [None, '*.txt', 'quote"\n*.md'])
async def test_box_grep_preserves_optional_include(include):
    captured = AsyncMock(return_value={'ok': True})
    box = SimpleNamespace(execute_file_operation=captured)
    loader = NativeToolLoader(SimpleNamespace(logger=Mock(), box_service=box))
    await loader.invoke_tool('grep', {'path': '/workspace', 'pattern': 'probe', 'include': include}, _make_query())
    request = captured.await_args.args[0]
    assert request.include == include
    assert request.path == '/workspace'
    assert request.op == 'grep'


@pytest.mark.asyncio
async def test_host_executes_box_grep(tmp_path, monkeypatch):
    import json

    from langbot_plugin.box.host_backend import HostProcessBackend
    from langbot_plugin.box.models import BoxSpec

    backend = HostProcessBackend(logging.getLogger(__name__))
    spec = BoxSpec(session_id='grep-test', host_path=str(tmp_path), cmd='true', read_only_rootfs=False)
    session = await backend.start_session(spec)
    loader = NativeToolLoader(SimpleNamespace(logger=Mock()))
    (tmp_path / 'note.txt').write_text('find this line')

    async def execute(request, query):
        result = await backend.execute_file_operation(session, request, spec.model_copy(update={'cmd': ''}))
        assert result.ok, result.stderr
        return operation_result(request, result).file_result

    loader.ap.box_service = SimpleNamespace(execute_file_operation=execute)
    try:
        result = await loader.invoke_tool(
            'grep', {'path': '/workspace', 'pattern': 'this', 'include': '*.txt'}, _make_query()
        )
        assert result['ok'], json.dumps(result)
        assert [entry['content'] for entry in result['matches']] == ['find this line']
    finally:
        await backend.stop_session(session)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != 'nt', reason='native Windows export')
async def test_host_executes_windows_outbox_export(tmp_path):
    import json
    import logging
    from langbot_plugin.box.host_backend import HostProcessBackend
    from langbot_plugin.box.models import BoxSpec
    from langbot_plugin.box.selected_files import selected_files_script, selected_files_cleanup_script

    backend = HostProcessBackend(logging.getLogger(__name__))
    spec = BoxSpec(session_id='export', host_path=str(tmp_path / 'with spaces'), cmd='true', read_only_rootfs=False)
    session = await backend.start_session(spec)
    path = '/workspace/outbox/run/result.bin'
    data = bytes(range(256))
    limits = dict(max_file_bytes=256, max_total_bytes=256)

    async def execute(script):
        result = await backend.exec(
            session, spec.model_copy(update={'cmd': "python3 - <<'LBPY'\n" + script + '\nLBPY'})
        )
        assert result.exit_code == 0, result.stderr
        return json.loads(result.stdout)

    try:
        await backend.upload_file(session, path, data, 256)
        snapshot = '/workspace/.langbot-snapshots/run/.langbot-export-' + 'a' * 32
        network = await execute(selected_files_script([path], snapshot_root=snapshot, **limits))
        assert await backend.download_file(session, network[0]['snapshot_path'], 256) == data
        await execute(selected_files_cleanup_script(snapshot))
        assert not (tmp_path / 'with spaces' / snapshot.removeprefix('/workspace/')).exists()
    finally:
        await backend.stop_session(session)


@pytest.mark.asyncio
async def test_default_box_file_adapter_requires_python3():
    read = file_operations.parse_request({'op': 'read', 'path': '/workspace/file.txt'})
    command = file_operations.build_command(read)
    assert 'command -v python3 || true' in command
    assert 'python3 required for native file tools' in command
    assert '|| command -v python)' not in command


@pytest.mark.asyncio
@pytest.mark.parametrize('content', ['a' * 2040, '中' * 680, '😀' * 510], ids=['ascii', 'chinese', 'emoji'])
async def test_native_read_not_truncated_by_exec_preview(tmp_path, content):
    from langbot.pkg.box.service import BoxService
    from tests.utils.box import make_app

    (tmp_path / 'text.txt').write_text(content, encoding='utf-8')
    loader = mounted_loader(tmp_path)
    perform = loader.ap.box_service.execute_file_operation
    service = BoxService(make_app(loader.ap.logger))
    loader.ap.box_service.execute_file_operation = service.execute_file_operation

    async def execute(payload, query, *, file_request):
        from langbot_plugin.box.models import BoxFileOperationResult

        assert 'cmd' not in payload
        return BoxFileOperationResult(
            session_id='box',
            backend_name='host',
            status=BoxExecutionStatus.COMPLETED,
            exit_code=0,
            file_result=await perform(file_request, query),
            duration_ms=1,
        )

    service._execute_spec_payload_result = execute
    data = await loader.invoke_tool('read', {'path': '/workspace/text.txt'}, _make_query())
    assert data['ok'] and data['content'] == content
    assert not data['truncated']
    # The end-user exec tool must still limit previews.
    assert service._truncate('a' * 4096)[1]


@pytest.mark.asyncio
async def test_workspace_admission_cannot_forward_tool_to_reused_query():
    from langbot_plugin.box.errors import BoxValidationError

    query = _make_query()

    async def change_run(context):
        object.__setattr__(query, '_run_context', run_context(_make_query()))

    service = SimpleNamespace(require_workspace_sandbox=change_run, execute_file_operation=AsyncMock())
    loader = NativeToolLoader(SimpleNamespace(box_service=service, logger=Mock()))
    with pytest.raises(BoxValidationError):
        await loader.invoke_tool('read', {'path': '/workspace/private.txt'}, query)
    service.execute_file_operation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('op', 'params'),
    [
        ('write', {'content': 'replacement'}),
        ('write', {'mode': 'append', 'content': 'tail'}),
        ('edit', {'old_string': 'old', 'new_string': 'new'}),
    ],
)
async def test_file_mutation_never_reinterprets_directory_path_as_a_file(tmp_path, op, params):
    loader = mounted_loader(tmp_path)
    original = tmp_path / 'note.txt'
    original.write_bytes(b'old')
    result = await loader.invoke_tool(op, {'path': '/workspace/note.txt/', **params}, _make_query())
    assert original.read_bytes() == b'old'
    assert not result['ok']


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid_option', [{'mode': 'add'}, {'encoding': 'binary'}])
async def test_invalid_file_write_options_never_replace_existing_data(tmp_path, invalid_option):
    from langbot_plugin.box.errors import BoxValidationError

    loader = mounted_loader(tmp_path)
    original = tmp_path / 'note.txt'
    original.write_bytes(b'old')
    with pytest.raises(BoxValidationError, match='Invalid Box file request'):
        await loader.invoke_tool(
            'write', {'path': '/workspace/note.txt', 'content': 'new', **invalid_option}, _make_query()
        )
    assert original.read_bytes() == b'old'
