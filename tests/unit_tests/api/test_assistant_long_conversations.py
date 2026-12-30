"""A long conversation must not make every step of its run serialize and parse the whole history again."""

import json
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.api.http.service import assistant as module
from langbot.pkg.api.http.service import assistant_context
from langbot.pkg.entity.persistence.assistant import AssistantConversation
from langbot.pkg.persistence.media import reject_internal_references_in
from tests.unit_tests.api.test_assistant_batches import calls, results
from tests.unit_tests.api.test_assistant_runs import script
from tests.unit_tests.api.test_management_assistant import assistant, context  # noqa: F401


def lookup():
    return 'workspace_call', {'operation_id': 'pipeline.list', 'arguments': {}}


def record_saves(ap, monkeypatch):
    """Which conversation updates carried the history, and which only claimed the revision."""
    saves = []
    execute = ap.persistence_mgr.execute_async

    async def recording(statement, *args, **kwargs):
        if isinstance(statement, sa.sql.Update) and statement.table.name == AssistantConversation.__tablename__:
            saves.append('messages' in statement.compile().params)
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(ap.persistence_mgr, 'execute_async', recording)
    return saves


async def test_lookups_save_the_history_once_each(assistant, monkeypatch):  # noqa: F811
    service, ap, provider = assistant
    ap.pipeline_service.get_pipelines = AsyncMock(return_value=[])
    script(provider, calls(lookup(), lookup()), Message(role='assistant', content='Done'))
    c = context()
    created = await service.create(c)
    saves = record_saves(ap, monkeypatch)
    frames = []

    async def on_event(frame):
        frames.append(frame)

    done = await service.turn(c, created['uuid'], 0, 'go', on_event=on_event)

    # Per lookup: claim the revision before it, save its result after it. Then the final answer.
    assert saves[-5:] == [False, True, False, True, True]
    saved = await service.get(c, created['uuid'])
    assert saved['status'] == 'ready' and set(results(saved)) == {'c0', 'c1'}
    assert json.dumps(saved['messages']) == json.dumps(done['messages'])

    # Each result is parsed for the first snapshot that shows it and reused by the later ones.
    shown = [frame['data']['messages'] for frame in frames if frame['kind'] == 'snapshot']
    first = [
        next(m['tool'] for m in messages if 'tool' in m) for messages in shown if any('tool' in m for m in messages)
    ]
    assert len(first) > 1 and all(view is first[0] for view in first)
    assert service.public_view(saved)['messages'] == service.public_view(done)['messages']


async def test_writes_are_still_saved_before_they_run(assistant, monkeypatch):  # noqa: F811
    service, ap, provider = assistant
    proposal = 'workspace_call', {'operation_id': 'pipeline.create', 'arguments': {'pipeline_data': {'name': 'A'}}}
    provider.invoke_llm.side_effect = [calls(proposal), Message(role='assistant', content='Done')]
    c = context()
    created = await service.create(c)
    turn = await service.turn(c, created['uuid'], 0, 'go')
    saves = record_saves(ap, monkeypatch)
    before = []
    ap.pipeline_service.create_pipeline.side_effect = lambda *args, **kwargs: before.append(list(saves)) or 'id'
    await service.turn(c, created['uuid'], turn['revision'], approved=True)
    assert before and before[0][-1] is True


async def test_a_stopped_run_is_noticed_before_the_next_lookup(assistant):  # noqa: F811
    service, _, _ = assistant
    c = context()
    conversation = await service.get(c, (await service.create(c))['uuid'])
    conversation['revision'] += 1
    with pytest.raises(module.AssistantError, match='stale_turn'):
        await service._save(c, conversation, 'running', messages=False)


def test_a_tool_view_follows_a_changed_call():
    message, views = {'role': 'tool'}, {}
    first = module._tool_view(message, '{"ok": true}', {'name': 'exec', 'arguments': '{"a": 1}'}, views)
    assert module._tool_view(message, '{"ok": true}', {'name': 'exec', 'arguments': '{"a": 1}'}, views) is first
    changed = module._tool_view(message, '{"ok": true}', {'name': 'exec', 'arguments': '{"a": 2}'}, views)
    assert changed['arguments'] == {'a': 2}


@pytest.mark.parametrize('limit', [1, 3, 80, 1000])
def test_only_the_newest_facts_are_collected(limit):
    messages = []
    for index in range(60):
        messages += [
            calls(('exec', {'n': index}), ('exec', {'m': index})).model_dump(mode='json'),
            {'role': 'tool', 'content': json.dumps({'id': index, 'selected': {'x': index}})},
            {'role': 'tool', 'content': json.dumps([index])},
        ]
    everything = assistant_context._facts(messages, 10**9)
    assert len(everything) == 240 and everything[0].startswith('Called exec: {"n": 0}')
    assert assistant_context._facts(messages, limit) == everything[-limit:]


@pytest.mark.parametrize(
    'value',
    [
        'langbot-resource://' + 'a' * 36,
        [{'content': [{'url': 'langbot-resource://' + 'a' * 36}]}],
        {'langbot-resource://' + 'a' * 36: 1},
        ({'x': ('see langbot-resource://' + 'a' * 36,)},),
    ],
)
def test_catalog_references_are_rejected_anywhere_in_a_json_value(value):
    with pytest.raises(ValueError):
        reject_internal_references_in(value)
    reject_internal_references_in([{'url': 'https://example.com', 'n': None, 'f': 1.5, 'b': True}])
