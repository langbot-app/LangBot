"""The management assistant releases its own E2B session at the approval boundary."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.box.assistant import AssistantSandbox
from langbot.pkg.box.runner import RunnerBoxService
from tests.unit_tests.api.test_assistant_batches import calls, create
from tests.unit_tests.api.test_management_assistant import assistant, context  # noqa: F401
from tests.unit_tests.box.test_assistant_sandbox import SESSION, box, status  # noqa: F401


async def test_e2b_assistant_approval_and_resume_release_each_generation(assistant, box):  # noqa: F811
    service, ap, provider = assistant
    ap.box_service = box
    box.assistant = AssistantSandbox(box)
    selected = {'revision': 'rev', 'config': {'template': 'qa'}}
    box.resolve_workspace_selection.return_value = {'backend': 'e2b', 'e2b': selected, 'limits': {}}
    status(box, backend={'name': 'e2b', 'available': True}, features=['durable_workspace', 'durable_turn_release'])
    info = {**SESSION, 'session_id': 'assistant-backend-e2b-rev', 'backend_name': 'e2b', 'durable_turn_tracked': True}
    first, second = [{**info, 'session_generation': generation} for generation in ('g1', 'g2')]
    box.create_session.side_effect = [first, second]
    box.client.get_sessions.side_effect = [[first], [second]]
    box.client.finish_durable_turn = AsyncMock(return_value=True)
    provider.invoke_llm.side_effect = [
        calls(('read', {'path': 'summary.txt'})),
        calls(create('Daily')),
        calls(('read', {'path': 'summary.txt'})),
        Message(role='assistant', content='Done'),
    ]
    request = context()
    created = await service.create(request)
    waiting = await service.turn(request, created['uuid'], 0, 'Check the summary and propose a pipeline')
    assert waiting['status'] == 'approval'
    box.client.finish_durable_turn.assert_awaited_once()
    resumed = await service.turn(request, created['uuid'], waiting['revision'], approved=True)
    assert resumed['status'] == 'ready'
    receipts = box.client.finish_durable_turn.await_args_list
    opens = box.create_session.await_args_list
    assert len(opens) == len(receipts) == 2
    turn_ids = []
    for call, release, session in zip(opens, receipts, [first, second], strict=True):
        assert call.kwargs['selected_backend'] == 'e2b' and call.kwargs['selected_e2b_config'] == selected
        turn_id = call.args[1]['durable_turn_id']
        assert release.args[:3] == (session['session_id'], session['session_generation'], turn_id)
        turn_ids.append(turn_id)
    assert turn_ids[0] != turn_ids[1]


async def test_managed_global_binding_never_claims_the_assistant_workspace(box):  # noqa: F811
    box.managed_admission_required = True
    box.client.finish_durable_turn = AsyncMock()
    session = {'session_id': 'global', 'session_generation': 'g1', 'backend_name': 'e2b', 'status': 'idle'}
    box.create_session.return_value = session
    box.client.get_sessions.return_value = [session]
    api = RunnerBoxService(box)
    request = context()
    query = SimpleNamespace()
    async with AssistantSandbox(box).turn():
        assert (await api.acquire(request, {'reuse_key': 'global'}, query))['id'] == 'global'
        await api.bind(request, query, 'active-run', 'global')
    acquired = box.create_session.await_args.args[1]
    assert acquired['session_id'] == 'global'
    assert 'durable_workspace' not in acquired and 'durable_turn_id' not in acquired
    assert query._box_binding.session_id == 'global' and query._box_binding.session_generation == 'g1'
    box.client.finish_durable_turn.assert_not_awaited()


@pytest.mark.parametrize('failure', [RuntimeError, asyncio.CancelledError])
async def test_release_timeout_preserves_original_turn_outcome(box, failure):  # noqa: F811
    sandbox = AssistantSandbox(box)
    status(box, features=['durable_workspace', 'durable_turn_release'])
    box.create_session.return_value = {**SESSION, 'durable_turn_tracked': True}
    box.client.finish_durable_turn = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(failure, match='interrupted'):
        async with sandbox.turn():
            await sandbox.call(context(), 'read', {'path': 'summary.txt'})
            raise failure('interrupted')
    box.client.finish_durable_turn.assert_awaited_once()
