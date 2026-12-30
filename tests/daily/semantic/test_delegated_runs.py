"""Follow Agent Team attempts through real Workspace delegation and durable Agent runs."""

from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.api.application import ApplicationAPI, ApplicationAPIException
from langbot.pkg.api.application.plugin_permissions import installation_request
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.plugin import PluginSetting
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_artifact_handoffs import EXECUTION, _core
from tests.unit_tests.agent import test_orchestrator_integration as fixtures

pytestmark = pytest.mark.daily_semantic
PLUGIN = Path(__file__).resolve().parents[3] / 'plugins/misc/AgentTeam'
WORKER = replace(EXECUTION, trigger_principal=None)
GRANTS = {
    'workspace_operations': [
        'agent.list',
        'agent.delegation.submit',
        'agent.delegation.receipt',
        'agent.delegation.cancel',
    ],
    'capabilities': ['schedule.sandbox'],
}


def _load_team():
    # The dedicated plugin worker imports siblings from the package root.
    with patch.object(sys, 'path', [str(PLUGIN), *sys.path]), patch.dict(sys.modules):
        return runpy.run_path(str(PLUGIN / 'main.py'))['AgentTeam']


class _Team(_load_team()):
    def __init__(self, api, sender, storage, loss):
        super().__init__()
        self.api = api
        self.sender = sender
        self.storage = storage
        self.loss = loss

    @property
    def workspace(self):
        return self

    async def get_plugin_storage_keys(self):
        return list(self.storage)

    async def get_plugin_storage(self, key):
        return self.storage[key]

    async def set_plugin_storage(self, key, value):
        self.storage[key] = value

    async def call(self, operation, **kwargs):
        admission = operation == 'agent.delegation.submit'
        if admission and self.loss == 'before':
            raise TimeoutError('lost request')
        try:
            result = await self.api.execute(operation, self.sender, kwargs)
        except ApplicationAPIException as exc:
            if exc.error.status_code == 404:
                return {'ok': False, 'error': {'code': exc.error.code}}
            raise
        if admission and self.loss == 'after':
            raise TimeoutError('lost acknowledgement')
        return {'ok': True, 'result': result}


@asynccontextmanager
async def _installation(root, storage, runner, *, initialize=False, loss=None):
    async with _core(root, initialize=initialize) as (host, schedules, queue):
        host.workspace_service = schedules.ap.workspace_service
        host.application_api = ApplicationAPI(host)
        host.plugin_connector = runner
        sender = installation_request(host, WORKER, 'team', GRANTS)
        if initialize:
            async with queue.store.engine.begin() as conn:
                await conn.execute(
                    sa.insert(PluginSetting).values(
                        workspace_uuid=WORKER.workspace_uuid,
                        plugin_author='langbot-team',
                        plugin_name='AgentTeam',
                        installation_uuid='team',
                        permission_declaration=GRANTS,
                        permission_snapshot=GRANTS,
                        permission_grants=GRANTS,
                    )
                )
                await conn.execute(
                    sa.insert(Agent).values(
                        uuid='review',
                        name='Reviewer',
                        workspace_uuid=WORKER.workspace_uuid,
                        config={'runner': {'id': fixtures.RUNNER_ID}, 'runner_config': {fixtures.RUNNER_ID: {}}},
                    )
                )
        yield _Team(host.application_api, sender, storage, loss), queue


async def _submit(team, board, agent, prompt):
    card = {'id': agent, 'number': len(board['cards']) + 1, 'title': agent, 'attempts': [], 'state': 'todo'}
    board['cards'].append(card)
    await team.submit(board, card, {'id': agent, 'name': agent}, prompt)
    return card['attempts'][0]


def _answer(content):
    return {
        'type': 'run.completed',
        'data': {'message': {'role': 'assistant', 'content': content}, 'finish_reason': 'stop'},
    }


@pytest.mark.contract('semantic_delegation_restart')
@semantic_examples
@given(
    loss=st.sampled_from(['before', 'after']),
    prompt=st.text(alphabet='AB 中📦', min_size=1, max_size=24),
    polls=st.integers(1, 4),
)
@example(loss='before', prompt='month end', polls=3)
@example(loss='after', prompt='报告📦', polls=1)
async def test_board_recovers_one_durable_assignment_after_an_ambiguous_submit(loss, prompt, polls):
    storage = {}
    instruction = 'Write ' + prompt
    runner = fixtures.FakePluginConnector([_answer('ready')])
    with TemporaryDirectory() as root:
        async with _installation(root, storage, runner, initialize=True, loss=loss) as (team, queue):
            with pytest.raises(TimeoutError):
                await _submit(team, await team.load(), 'report', instruction)
            [card] = (await team.load())['cards']
            ref = card['attempts'][0]['ref']
            async with queue.store.engine.connect() as conn:
                before = list(await conn.scalars(sa.select(AgentRun.run_id)))
            assert len(before) == int(loss == 'after')
        # Reopen both services. Only the plugin snapshot and SQLite ledger survive.
        async with _installation(root, storage, runner) as (team, queue):
            for _ in range(polls):
                board = await team.sync(await team.load())
                assert not board['unavailable']
            [queued] = board['cards'][0]['attempts']
            assert queued['ref'] == ref and queued['status'] == 'queued'
            if before:
                assert before == [queued['agent_run']]
            assert await queue.process_next(WORKER)
            assert not await queue.process_next(WORKER)
            [context] = runner.contexts
            assert context['event']['data']['instruction'] == instruction
            assert context['run_id'] == queued['agent_run']
            final = await team.sync(await team.load())
            [card] = final['cards']
            [receipt] = card['attempts']
            assert (card['state'], receipt['output'], receipt['ref']) == ('done', 'ready', ref)
            assert await team.sync(await team.load()) == final


@pytest.mark.contract('semantic_delegation_reply')
@semantic_examples
@given(
    size=st.one_of(st.sampled_from([3999, 4000, 4001, 19999, 20000, 20001]), st.integers(1, 22000)),
    symbol=st.sampled_from(['A', '文', '📦']),
    terminal=st.booleans(),
    tools=st.integers(0, 4),
)
@example(size=4000, symbol='文', terminal=False, tools=0)
@example(size=20001, symbol='📦', terminal=True, tools=2)
@example(size=5, symbol='A', terminal=False, tools=1)
async def test_plugin_and_board_use_their_own_text_limits_on_the_final_answer(size, symbol, terminal, tools):
    text = ('A' + symbol * size)[:size]
    content = [
        {'type': 'text', 'text': text[: size // 2]},
        {'type': 'file', 'text': 'attachment'},
        {'type': 'text', 'text': text[size // 2 :]},
    ]
    # Tool messages can follow the last assistant answer before an empty completion.
    events = [
        {
            'type': 'message.completed',
            'data': {'message': {'role': 'assistant', 'content': 'draft' if terminal else content}},
        }
    ]
    for index in range(tools):
        tool = {'role': 'tool', 'tool_call_id': str(index), 'content': 'archived'}
        events.append({'type': 'message.completed', 'data': {'message': tool}})
    events.append(_answer(content) if terminal else {'type': 'run.completed', 'data': {'finish_reason': 'stop'}})
    runner = fixtures.FakePluginConnector(events)
    with TemporaryDirectory() as root:
        async with _installation(root, {}, runner, initialize=True) as (team, queue):
            board = await team.load()
            attempt = await _submit(team, board, 'report', 'Report')
            assert await queue.process_next(WORKER)
            response = await team.call('agent.delegation.receipt', request_id=attempt['ref'])
            run = response['result']
            assert run['status'] == 'completed', run
            assert (run['result_summary'], run['truncated']) == (text[:20000], size > 20000)
            [card] = (await team.sync(board))['cards']
            [shown] = card['attempts']
            assert card['state'] == 'done' and shown['agent_run'] == run['run_id']
            assert (shown['output'], shown['truncated']) == (text[:4000], size > 4000)


@pytest.mark.contract('semantic_delegation_siblings')
@semantic_examples
@given(
    stopped=st.sampled_from(['report', 'review']),
    stop=st.sampled_from(['cancel', 'edit']),
    reverse=st.booleans(),
    suffix=st.integers(0, 9999),
)
@example(stopped='report', stop='cancel', reverse=True, suffix=0)
@example(stopped='review', stop='edit', reverse=False, suffix=9)
async def test_ending_one_queued_assignment_preserves_its_siblings_result(stopped, stop, reverse, suffix):
    agents = ['review', 'report'] if reverse else ['report', 'review']
    live = next(agent for agent in agents if agent != stopped)
    runner = fixtures.FakePluginConnector([_answer('done')])
    with TemporaryDirectory() as root:
        async with _installation(root, {}, runner, initialize=True) as (team, queue):
            board = await team.load()
            attempts = {agent: await _submit(team, board, agent, f'{agent}:{suffix}') for agent in agents}
            if stop == 'cancel':
                await team.call('agent.delegation.cancel', request_id=attempts[stopped]['ref'])
                expected = ('cancelled', 'caller_cancelled')
            else:
                config = {
                    'runner': {'id': fixtures.RUNNER_ID},
                    'runner_config': {fixtures.RUNNER_ID: {'model': 'changed'}},
                }
                async with queue.store.engine.begin() as conn:
                    await conn.execute(sa.update(Agent).where(Agent.uuid == stopped).values(config=config))
                expected = ('failed', 'dispatch_rejected')
            for _ in range(1 if stop == 'cancel' else 2):
                assert await queue.process_next(WORKER)
            assert not await queue.process_next(WORKER)
            [context] = runner.contexts
            assert context['run_id'] == attempts[live]['agent_run']
            assert context['event']['data']['instruction'] == f'{live}:{suffix}'
            final = await team.sync(await team.load())
            assert not final['unavailable']
            cards = {card['id']: card for card in final['cards']}
            [failed] = cards[stopped]['attempts']
            assert cards[stopped]['state'] == 'failed' and not failed['output']
            assert (failed['status'], failed['reason']) == expected
            [completed] = cards[live]['attempts']
            assert cards[live]['state'] == 'done' and completed['output'] == 'done'
            assert completed['agent_run'] == context['run_id']
