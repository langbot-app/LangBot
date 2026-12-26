"""Exercise private session commands and the following turn through the Host."""

import asyncio
import contextlib
from unittest.mock import Mock

import pytest
from langbot_plugin.api.definition.abstract.platform.adapter import AbstractMessagePlatformAdapter
from langbot_plugin.api.definition.components.runner import Runner, RunnerContext
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.api.entities.builtin.runner import RunnerResult, SessionControls, SessionReply, SessionSetting

from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.session_controls import busy_text
from langbot.pkg.agent.runner.persistent_state_store import reset_persistent_state_store
from tests.unit_tests.agent import test_orchestrator_integration as harness
from tests.unit_tests.platform.test_bot_command_routing import make_message_event, session_bot


clean_agent_state = harness.clean_agent_state
pytestmark = [pytest.mark.integration, pytest.mark.sdk_core, pytest.mark.contract('execution_routing')]


class SessionRunner(Runner):
    def __init__(self):
        super().__init__()
        self.effort = {'first': 'medium', 'second': 'medium'}
        self.commands = []
        self.turns = []

    async def manage_session(self, ctx, request):
        state = ctx.state.conversation
        selected = state.get('selected', 'first')
        self.commands.append((ctx.actor.actor_id, request.operation, request.argument))
        if request.operation == 'sessions':
            return SessionReply(text='1. First\n2. Second', changes={'page': list(self.effort)})
        if request.operation == 'resume':
            target = state['page'][int(request.argument) - 1]
            return SessionReply(text=target, changes={'selected': target})
        if request.operation == 'current':
            return SessionReply(text=selected)
        if request.operation == 'describe':
            return SessionReply(
                settings={
                    'effort': SessionSetting(
                        current=self.effort[selected], allowed=['medium', 'high'], scope='session', writable=True
                    ),
                    'fast': SessionSetting(current='off', allowed=['off', 'on'], scope='session', writable=True),
                }
            )
        assert request.operation == 'effort'
        self.effort[selected] = request.argument
        return SessionReply(text=request.argument)

    async def run(self, ctx):
        selected = ctx.state.conversation['selected']
        self.turns.append((ctx.input.to_text(), selected, self.effort[selected]))
        yield RunnerResult.message_completed(ctx.run_id, Message(role='assistant', content='direct reply'))


async def test_scoped_commands_and_next_turn_reach_selected_session(clean_agent_state):
    runner = SessionRunner()
    runner.bind_runtime(plugin_runtime_handler=Mock())
    bot, policy = session_bot()
    ap = bot.ap
    host = harness.FakeApplication(ap.plugin_connector, clean_agent_state)
    ap.persistence_mgr = host.persistence_mgr
    ap.plugin_connector.is_enable_plugin = True
    ap.agent_run_orchestrator = AgentRunOrchestrator(host, ap.runner_registry)
    descriptor = ap.runner_registry.get.return_value
    descriptor.capabilities.steering = True
    descriptor.raw_manifest['metadata']['session_controls'] = SessionControls(
        owners_config='owners',
        commands={name: {'en_US': name} for name in ('sessions', 'resume', 'current', 'effort', 'fast')},
    ).model_dump()
    config = ap.pipeline_mgr.get_pipeline_by_uuid.return_value.pipeline_entity.config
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

    async def send(text, chat_id='1001'):
        event = make_message_event(text, chat_id=chat_id)
        query, _ = await bot._begin_message(event, adapter)
        try:
            if text.startswith('/'):
                policy.send_command_reply.reset_mock()
                if not await bot._try_handle_plugin_command(event, adapter):
                    policy.send_command_reply.assert_not_awaited()
                    return None
                return str(policy.send_command_reply.await_args.args[1])
            await ap.message_policy_mgr.bind_query(query, config)
            query.session = await ap.sess_mgr.get_session(query)
            await ap.sess_mgr.get_conversation(query, query.session, [], query.pipeline_uuid, query.bot_uuid)
            if await ap.agent_run_orchestrator.try_claim_steering_from_query(query):
                return str(policy.send_command_reply.await_args.args[1])
            return [msg.content async for msg in ap.agent_run_orchestrator.run_from_query(query)]
        finally:
            await ap.query_pool.remove_query(query)

    assert await send('/sessions', chat_id='stranger') is None
    assert not runner.commands
    assert '2. Second' in await send('/sessions')
    assert 'second' in await send('/resume 2')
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
    assert 'second' in await send('/current')
    assert runner.turns == [('continue', 'second', 'high')]
    assert runner.effort == {'first': 'medium', 'second': 'high'}
    assert {actor for actor, _, _ in runner.commands} == {'1001'}
    assert [(op, arg) for _, op, arg in runner.commands if op != 'describe'] == [
        ('sessions', ''),
        ('resume', '2'),
        ('effort', 'high'),
        ('current', ''),
    ]
