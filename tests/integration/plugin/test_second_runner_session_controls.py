"""A second Runner uses numeric budgets and has no Fast equivalent."""

import contextlib
from unittest.mock import Mock

import pytest
from langbot_plugin.api.definition.abstract.platform.adapter import AbstractMessagePlatformAdapter
from langbot_plugin.api.definition.components.runner import Runner, RunnerContext
from langbot_plugin.api.entities.builtin.runner import SessionControls, SessionReply, SessionSetting

from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.persistent_state_store import reset_persistent_state_store
from tests.unit_tests.agent import test_orchestrator_integration as harness
from tests.unit_tests.platform.test_bot_command_routing import make_message_event, runner_command, session_bot


clean_agent_state = harness.clean_agent_state
pytestmark = [pytest.mark.integration, pytest.mark.sdk_core, pytest.mark.contract('execution_routing')]


class BudgetRunner(Runner):
    levels = {'low': 256, 'high': 4096}

    def __init__(self):
        super().__init__()
        self.budgets = {'A': 256, 'B': 256}
        self.writes = []
        self.turns = []

    async def manage_session(self, ctx, request):
        state = ctx.state.conversation
        selected = state.get('selected', 'A')
        if request.operation == 'sessions':
            return SessionReply(text='1. A\n2. B', changes={'page': ['A', 'B']})
        if request.operation == 'resume':
            target = state['page'][int(request.argument) - 1]
            return SessionReply(text=target, changes={'selected': target})
        if request.operation == 'describe':
            current = next(level for level, value in self.levels.items() if value == self.budgets[selected])
            return SessionReply(
                settings={
                    'effort': SessionSetting(current=current, allowed=list(self.levels), scope='session', writable=True)
                }
            )
        self.writes.append((selected, request.operation, request.argument))
        assert request.operation == 'effort'
        self.budgets[selected] = self.levels[request.argument]
        return SessionReply(text=str(self.budgets[selected]))

    async def run(self, ctx):
        selected = ctx.state.conversation.get('selected', 'A')
        self.turns.append((ctx.input.to_text(), selected, self.budgets[selected]))


@pytest.mark.parametrize('kind', ['pipeline', 'agent'])
@pytest.mark.parametrize('legacy_duplicate', [False, True])
async def test_numeric_effort_uses_selected_session_on_both_routes(clean_agent_state, kind, legacy_duplicate):
    bot, policy = session_bot(kind)
    ap = bot.ap
    host = harness.FakeApplication(ap.plugin_connector, clean_agent_state)
    ap.persistence_mgr = host.persistence_mgr
    ap.plugin_connector.is_enable_plugin = True
    ap.agent_run_orchestrator = AgentRunOrchestrator(host, ap.runner_registry)
    descriptor = ap.runner_registry.get.return_value
    descriptor.raw_manifest['metadata']['session_controls'] = SessionControls(
        owners_config='owners', commands={name: {'en_US': name} for name in ('sessions', 'resume', 'effort', 'fast')}
    ).model_dump()
    if legacy_duplicate:
        ap.plugin_connector.list_commands.return_value = [runner_command('author/example')]
        ap.plugin_connector.execute_command = Mock(side_effect=AssertionError('ordinary handler took /sessions'))
    runner = BudgetRunner()
    runner.bind_runtime(plugin_runtime_handler=Mock())

    async def transport(*, context, **kwargs):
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
            if event._selected_route['target_type'] == 'agent':
                await bot._dispatch_eba_event_to_processor(event, adapter, event._selected_route)
                trace = bot._record_event_route_trace.await_args.kwargs
                assert trace['status'] == 'delivered', trace['text']
            else:
                config = ap.pipeline_mgr.get_pipeline_by_uuid.return_value.pipeline_entity.config
                await ap.message_policy_mgr.bind_query(query, config)
                query.session = await ap.sess_mgr.get_session(query)
                await ap.sess_mgr.get_conversation(query, query.session, [], query.pipeline_uuid, query.bot_uuid)
                async for _ in ap.agent_run_orchestrator.run_from_query(query):
                    pass
        finally:
            await ap.query_pool.remove_query(query)

    assert '2. B' in await send('/sessions')
    assert 'B' in await send('/resume 2')
    assert '4096' in await send('/effort high')
    reset_persistent_state_store()
    await send('continue')
    assert runner.turns == [('continue', 'B', 4096)]
    help_text = await send('/help')
    assert '/effort' in help_text and '/fast' not in help_text
    assert 'low' in await send('/effort extreme')
    await send('/fast on')
    assert runner.writes == [('B', 'effort', 'high')]
    assert runner.budgets == {'A': 256, 'B': 4096}

    # A second binding in the same private chat must not inherit B.
    bot._resolve_eba_event_binding.return_value['target_type'] = 'agent' if kind == 'pipeline' else 'pipeline'
    await send('other binding')
    assert runner.turns[-1] == ('other binding', 'A', 256)
