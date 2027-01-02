"""From bot ingress to the desktop app-server protocol, without live accounts."""

import asyncio
import contextlib
import importlib
import json
from pathlib import Path
import shlex
import sys
from unittest.mock import Mock
from uuid import UUID

import pytest
import yaml

from langbot_plugin.api.definition.abstract.platform.adapter import AbstractMessagePlatformAdapter
from langbot_plugin.api.entities.builtin.runner.context import RunnerContext
from langbot_plugin.api.entities.builtin.runner import SessionControls

from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.session_controls import busy_text
from langbot.pkg.agent.runner.persistent_state_store import reset_persistent_state_store
from tests.unit_tests.agent import test_orchestrator_integration as harness
from tests.unit_tests.platform.test_bot_command_routing import make_message_event, session_bot


clean_agent_state = harness.clean_agent_state
pytestmark = [pytest.mark.integration, pytest.mark.sdk_core, pytest.mark.contract('execution_routing')]


async def test_scoped_commands_and_next_turn_reach_one_desktop_thread(clean_agent_state, tmp_path, monkeypatch):
    runners = Path(__file__).resolve().parents[3] / 'plugins/Runner'
    plugin = runners / 'codex-agent'
    monkeypatch.syspath_prepend(str(plugin))
    monkeypatch.delenv('LANGBOT_PLUGIN_RUNTIME_PROFILE', raising=False)
    for name in list(sys.modules):
        if name == 'pkg' or name.startswith('pkg.'):
            monkeypatch.delitem(sys.modules, name)
    try:
        runner = importlib.import_module('pkg.native_cli').NativeCodexRunner()
    finally:
        for name in list(sys.modules):
            if name == 'pkg' or name.startswith('pkg.'):
                sys.modules.pop(name)
    runner.bind_runtime(plugin_runtime_handler=Mock())
    ids = [str(UUID(int=i)) for i in (1, 2)]
    rows = {
        sid: dict(
            id=sid,
            name=f'Project {i}',
            source='vscode',
            cwd=str(tmp_path),
            model='alpha',
            reasoningEffort='medium',
            serviceTier='default',
        )
        for i, sid in enumerate(ids)
    }
    db = tmp_path / 'fixture.json'
    db.write_text(json.dumps(rows))
    bot, policy = session_bot()
    ap = bot.ap
    host = harness.FakeApplication(ap.plugin_connector, clean_agent_state)
    ap.persistence_mgr = host.persistence_mgr
    ap.plugin_connector.is_enable_plugin = True
    ap.agent_run_orchestrator = AgentRunOrchestrator(host, ap.runner_registry)
    descriptor = ap.runner_registry.get.return_value
    descriptor.id = 'plugin:langbot-team/CodexAgent/default'
    descriptor.plugin_author = 'langbot-team'
    descriptor.plugin_name = 'CodexAgent'
    descriptor.capabilities.steering = True
    manifest = yaml.safe_load((plugin / 'components/runner/default.yaml').read_text())
    controls = SessionControls.model_validate(manifest['spec']['session_controls'])
    descriptor.raw_manifest['metadata']['session_controls'] = controls.model_dump()
    config = ap.pipeline_mgr.get_pipeline_by_uuid.return_value.pipeline_entity.config
    config['ai'] = dict(
        runner={'id': descriptor.id},
        runner_config={
            descriptor.id: {
                'workspace': str(tmp_path),
                'desktop-owners-json': '{"bot-123":"1001"}',
                'command': shlex.join([sys.executable, str(runners / 'tests/fixtures/desktop_app_server.py')]),
                'env-json': {'CODEX_HOME': str(tmp_path)},
                'approval-policy': 'inherit',
                'sandbox-mode': 'inherit',
                'langbot-assets-enabled': False,
                'streaming': False,
                'timeout': 10,
            }
        },
    )

    entered, release = asyncio.Event(), asyncio.Event()

    async def transport(*, context, **kwargs):
        if 'session_control' not in context:
            entered.set()
            await release.wait()
        async with contextlib.aclosing(runner.invoke(RunnerContext.model_validate(context))) as stream:
            async for frame in stream:
                yield frame.model_dump(mode='json')

    ap.plugin_connector.run_runner = transport
    adapter = Mock(spec=AbstractMessagePlatformAdapter)

    async def send(text):
        event = make_message_event(text)
        query, _ = await bot._begin_message(event, adapter)
        try:
            if text.startswith('/'):
                policy.send_command_reply.reset_mock()
                assert await bot._try_handle_plugin_command(event, adapter)
                return str(policy.send_command_reply.await_args.args[1])
            await ap.message_policy_mgr.bind_query(query, config)
            query.session = await ap.sess_mgr.get_session(query)
            await ap.sess_mgr.get_conversation(query, query.session, [], query.pipeline_uuid, query.bot_uuid)
            if await ap.agent_run_orchestrator.try_claim_steering_from_query(query):
                return str(policy.send_command_reply.await_args.args[1])
            return [msg.content async for msg in ap.agent_run_orchestrator.run_from_query(query)]
        finally:
            await ap.query_pool.remove_query(query)

    assert 'Project 1' in await send('/sessions')
    assert ids[1] in await send('/resume 2')
    assert '/fast' in await send('/help')
    assert 'high' in await send('/effort high')
    reset_persistent_state_store()
    pending = asyncio.create_task(send('continue'))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert busy_text() in await send('follow-up')
        assert busy_text() in await send('/resume 1')
    finally:
        release.set()
        reply = await asyncio.wait_for(pending, timeout=10)
    assert reply == ['direct reply']
    assert ids[1] in await send('/current')
    assert json.loads(db.read_text())[ids[0]] == rows[ids[0]]
    rpc = [json.loads(line) for line in (tmp_path / 'rpc.log').read_text().splitlines()]
    assert [args['threadId'] for op, args in rpc if op == 'turn/start'] == [ids[1]]
    assert [args['input'] for op, args in rpc if op == 'turn/start'] == [[{'type': 'text', 'text': 'continue'}]]
    assert [args for op, args in rpc if op == 'thread/settings/update'] == [{'threadId': ids[1], 'effort': 'high'}]
    assert not any(op == 'thread/start' for op, _ in rpc)
