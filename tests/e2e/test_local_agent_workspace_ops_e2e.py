"""Real LocalAgent E2E coverage for progressive Workspace operations."""

from __future__ import annotations

import json
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.test_local_runner_fake_provider import (
    _binding,
    _content_text,
    _event,
    _free_port,
    _inject_llm_model,
    _invoke_payload_texts,
    _message_text,
    _package_local_agent_plugin,
    _run_local_agent_probe,
    _run_runner,
)
from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories
from langbot.pkg.agent.runner.persistent_state_store import reset_persistent_state_store

pytestmark = [pytest.mark.e2e, pytest.mark.local_agent]


WORKSPACE_OPERATION_IDS = [
    'bot.list',
    'bot.get',
    'pipeline.list',
    'pipeline.get',
    'model.llm.list',
    'model.llm.get',
    'plugin.list',
    'plugin.get',
    'monitoring.overview',
    'monitoring.sessions',
]

DOMAIN_OVERVIEW_EXPECTATIONS = {
    'bot': (('机器人',), ('Manage chat bots',)),
    'pipeline': (
        ('流水线', '聊天'),
        ('Create, configure, and manage message processing pipelines', 'Manage data processing pipelines'),
    ),
    'monitoring': (
        ('仪表盘', '监控审计'),
        ('Inspect system metrics', 'View system and workspace performance metrics'),
    ),
    'model': (
        ('模型',),
        ('Configure language models', 'Configure LLM, embedding, and reranking models'),
    ),
    'plugin': (
        ('插件',),
        (
            'Discover, install, configure, and inspect LangBot plugins',
            'Discover, install, configure, and inspect workspace extensions',
        ),
    ),
}


@pytest.fixture(scope='module')
def workspace_ops_e2e_tmpdir():
    """Create an isolated temporary directory for workspace operation E2E."""
    tmpdir = Path(tempfile.mkdtemp(prefix='langbot_workspace_ops_e2e_'))
    yield tmpdir
    for path in tmpdir.rglob('*'):
        if path.is_dir() and not path.is_symlink():
            path.chmod(path.stat().st_mode | stat.S_IWUSR)
    shutil.rmtree(tmpdir)


@pytest.fixture(scope='module')
def workspace_ops_e2e_port() -> int:
    """HTTP port for the isolated LangBot application."""
    return _free_port()


@pytest.fixture(scope='module')
def workspace_ops_runtime_ports() -> tuple[int, int]:
    """Control and debug ports for the isolated Plugin Runtime."""
    control_port = _free_port()
    debug_port = _free_port()
    while debug_port == control_port:
        debug_port = _free_port()
    return control_port, debug_port


@pytest.fixture(scope='module')
def workspace_ops_e2e_config_path(workspace_ops_e2e_tmpdir, workspace_ops_e2e_port, workspace_ops_runtime_ports):
    """Create an isolated plugin-enabled config for the workspace operation E2E."""
    import yaml

    config_path = create_minimal_config(workspace_ops_e2e_tmpdir, port=workspace_ops_e2e_port)
    create_test_directories(workspace_ops_e2e_tmpdir)
    config = yaml.safe_load(config_path.read_text(encoding='utf-8'))
    runtime_control_port, _runtime_debug_port = workspace_ops_runtime_ports
    config['api']['global_api_key'] = 'e2e-workspace-ops-key'
    config['plugin']['enable'] = True
    config['plugin']['runtime_ws_url'] = f'ws://127.0.0.1:{runtime_control_port}/control/ws'
    config['plugin']['enable_marketplace'] = False
    config['box']['enabled'] = False
    config['system']['jwt']['secret'] = 'e2e-workspace-ops-secret-key'
    config_path.write_text(yaml.safe_dump(config, default_flow_style=False), encoding='utf-8')
    _package_local_agent_plugin(workspace_ops_e2e_tmpdir)
    return config_path


@pytest.fixture(scope='module')
def workspace_ops_runtime_process(workspace_ops_e2e_tmpdir, workspace_ops_runtime_ports, workspace_ops_e2e_config_path):
    """Start the isolated SDK Plugin Runtime for this module."""
    del workspace_ops_e2e_config_path
    control_port, debug_port = workspace_ops_runtime_ports
    stdout_file = open(workspace_ops_e2e_tmpdir / 'plugin-runtime.stdout.log', 'wb')
    stderr_file = open(workspace_ops_e2e_tmpdir / 'plugin-runtime.stderr.log', 'wb')
    proc = subprocess.Popen(
        [
            sys.executable,
            '-m',
            'langbot_plugin.cli.__init__',
            'rt',
            '--ws-control-port',
            str(control_port),
            '--ws-debug-port',
            str(debug_port),
        ],
        cwd=workspace_ops_e2e_tmpdir,
        stdout=stdout_file,
        stderr=stderr_file,
        start_new_session=True,
    )
    yield proc
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    stdout_file.close()
    stderr_file.close()


def _workspace_tool_call(tool_name: str, arguments: dict[str, Any], call_id: str):
    """Build a scripted assistant message for a progressive workspace tool."""
    from langbot_plugin.api.entities.builtin.provider import message as provider_message

    return provider_message.Message(
        role='assistant',
        content='',
        tool_calls=[
            provider_message.ToolCall(
                id=call_id,
                type='function',
                function=provider_message.FunctionCall(
                    name=tool_name,
                    arguments=json.dumps(arguments, ensure_ascii=False),
                ),
            )
        ],
    )


def _final_workspace_response(*, messages, **_kwargs):
    """Echo the real workspace call result into the final model response."""
    tool_messages = [message for message in messages if getattr(message, 'role', None) == 'tool']
    assert tool_messages, 'workspace_call did not return a tool message to the model'
    workspace_result = _message_text(tool_messages[-1])
    assert workspace_result, 'workspace_call returned an empty result'
    return f'FINAL_REAL_WORKSPACE_DATA:{workspace_result}'


@pytest.mark.contract('agent_workspace_operations')
def test_local_agent_progressive_workspace_operations_e2e(
    workspace_ops_e2e_tmpdir: Path,
    workspace_ops_e2e_config_path,
    workspace_ops_runtime_process,
):
    """Exercise real Host -> LocalAgent -> Host workspace disclosure and persistence."""
    del workspace_ops_e2e_config_path, workspace_ops_runtime_process

    async def _run_probe(ap):
        fake_requester = await _inject_llm_model(ap)
        fake_requester.queue_llm_responses(
            _workspace_tool_call(
                'workspace_search',
                {'query': 'pipeline.list', 'limit': 10},
                'workspace-search-1',
            ),
            _workspace_tool_call(
                'workspace_describe',
                {'operation_id': 'pipeline.list'},
                'workspace-describe-1',
            ),
            _workspace_tool_call(
                'workspace_call',
                {'operation_id': 'pipeline.list', 'arguments': {}},
                'workspace-call-1',
            ),
            _final_workspace_response,
        )

        binding = _binding(
            binding_id='e2e-local-agent-workspace-ops-binding',
            runner_config={'workspace-direct-threshold': 8, 'max-tool-iterations': 5},
        )
        binding.resource_policy.allowed_workspace_operations = list(WORKSPACE_OPERATION_IDS)
        event = _event(
            event_id='e2e-local-agent-workspace-ops-event-001',
            conversation_id='e2e-local-agent-workspace-ops-conversation',
            text='Inspect the workspace pipeline catalog before answering.',
        )
        messages = await _run_runner(ap, event, binding)
        return messages, _invoke_payload_texts(fake_requester)

    try:
        messages, invoke_payload_texts = _run_local_agent_probe(workspace_ops_e2e_tmpdir, _run_probe)
    finally:
        reset_persistent_state_store()

    assert len(messages) == 1
    final_text = _content_text(messages[0].content)
    assert final_text.startswith('FINAL_REAL_WORKSPACE_DATA:')
    final_workspace_data = json.loads(final_text.split(':', 1)[1])
    assert final_workspace_data['ok'] is True
    assert final_workspace_data['operation']['id'] == 'pipeline.list'
    assert isinstance(final_workspace_data['result'], list)

    system_prompt = '\n'.join(invoke_payload_texts[0])
    assert 'Available workspace capability domains:' in system_prompt
    for domain, (labels, summaries) in DOMAIN_OVERVIEW_EXPECTATIONS.items():
        assert f'- {domain} (' in system_prompt
        assert any(f'- {domain} ({label},' in system_prompt for label in labels)
        assert any(summary in system_prompt for summary in summaries)

    db_path = workspace_ops_e2e_tmpdir / 'data' / 'langbot.db'
    with sqlite3.connect(str(db_path)) as connection:
        run_row = connection.execute(
            'SELECT run_id, status, status_reason FROM agent_run WHERE event_id = ?',
            ('e2e-local-agent-workspace-ops-event-001',),
        ).fetchone()
        assert run_row is not None
        run_id, status, status_reason = run_row
        assert status == 'completed'
        assert status_reason == 'stop'

        event_rows = connection.execute(
            'SELECT type, data_json FROM agent_run_event WHERE run_id = ? ORDER BY sequence',
            (run_id,),
        ).fetchall()

    event_types = [row[0] for row in event_rows]
    assert event_types[-2:] == ['message.completed', 'run.completed']
    assert event_types.count('tool.call.started') == 3
    assert event_types.count('tool.call.completed') == 3
    tool_started = [
        json.loads(data)['tool_name'] for event_type, data in event_rows if event_type == 'tool.call.started'
    ]
    tool_completed = [
        json.loads(data)['tool_name'] for event_type, data in event_rows if event_type == 'tool.call.completed'
    ]
    assert tool_started == ['workspace_search', 'workspace_describe', 'workspace_call']
    assert tool_completed == tool_started
