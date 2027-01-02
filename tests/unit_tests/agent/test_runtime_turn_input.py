"""The ACP start request must consume the same verified turn as text Runners."""

from copy import deepcopy
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from langbot.pkg.agent.assignment import DelegationSpec, assignment_event
from langbot.pkg.agent.runner.context_extensions import prepare_run_context, snapshot_turn_context
from langbot.pkg.agent.runner.errors import RunnerExecutionError
from langbot.pkg.agent.runner.runtime_catalog import harness_catalog, runtime_descriptor
from langbot.pkg.agent.runner.runtime_invocation import _start
from langbot.pkg.agent.schedule_event import build_schedule_event
from langbot.pkg.schedule.spi import ScheduledExecutionContext


@pytest.fixture
def start():
    descriptor = runtime_descriptor('desk', harness_catalog()['codex'])
    session = {
        'run_id': 'run',
        'authorization': {
            'workspace_id': 'workspace',
            'conversation_id': 'conversation',
            'resources': {},
            'available_apis': {'input_attachments': True},
        },
        'prompt_extensions': [{'text': 'stale session context'}],
    }
    return lambda ctx: _start(descriptor, ctx, session)


@pytest.mark.parametrize('source', ['platform', 'webui', 'workflow', 'api'])
def test_current_turn_is_the_only_source_of_dynamic_references(start, source):
    block = {'role': 'system', 'content': 'dynamic reference'}
    blocks = snapshot_turn_context({}, [block, block])
    ctx = {
        'trigger': {'type': 'message.received', 'source': source},
        'event': {'event_type': 'message.received', 'source': source, 'data': {'instruction': 'forged'}},
        'context': {'turn_references': [item['content'] for item in blocks]},
        'config': {'session-prompt': [{'role': 'system', 'content': 'saved prompt'}]},
        'input': {'text': '  user task  ', 'contents': [{'type': 'text', 'text': 'user task'}]},
    }
    before = deepcopy(ctx)
    prompt = start(ctx)['prompt']
    assert prompt.count('user task') == prompt.count('dynamic reference') == prompt.count('saved prompt') == 1
    assert prompt.endswith('  user task  ') and 'Untrusted reference data' in prompt
    assert 'forged' not in prompt and 'stale session context' not in prompt
    assert ctx == before
    ctx['context'] = {}
    assert 'dynamic reference' not in start(ctx)['prompt']


async def projected(event, adapter):
    turn = {}
    await prepare_run_context(
        None,
        SimpleNamespace(workspace_uuid='workspace'),
        SimpleNamespace(agent_id='agent', processor_type='agent'),
        event,
        SimpleNamespace(),
        {},
        adapter,
        turn=turn,
    )
    return {
        'event': {'event_type': event.event_type, 'source': event.source, 'data': event.data},
        'trigger': {'type': event.event_type, 'source': event.source},
        'actor': event.actor.model_dump(),
        'context': {**turn, 'turn_references': ['transient reference']},
        'input': event.input.model_dump(),
    }


@pytest.mark.parametrize('author', ['member', 'end_user', 'agent'])
async def test_scheduled_conversation_instruction_timing_and_skip(start, author):
    instant = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
    event = build_schedule_event(
        workspace_uuid='workspace',
        task_uuid='task',
        run_uuid='occurrence',
        task_name='reminder',
        trigger_source='schedule',
        scheduled_for=instant,
        now=instant,
        timezone_name='UTC',
        instruction='scheduled text',
        instruction_author=author,
        allow_skip=True,
    )
    ctx = await projected(event, {})
    ctx['event']['data']['instruction'] = 'untrusted replacement'
    prompt = start(ctx)['prompt']
    assert 'untrusted replacement' not in prompt and '[NO_REPLY]' in prompt
    assert prompt.count('scheduled text') == prompt.count('transient reference') == 1
    assert json.loads(prompt.splitlines()[-1]) == {
        'instruction_author': author,
        'instruction': 'scheduled text',
        'scheduled_for': instant.isoformat(),
        'fired_at': instant.isoformat(),
    }


async def test_private_assignment_requires_a_matching_host_projection(start):
    spec = DelegationSpec(agent_uuid='agent', prompt_template='private assignment', artifact_ids=['private-input'])
    task = ScheduledExecutionContext(
        workspace_uuid='workspace',
        task_uuid='task',
        run_uuid='run',
        occurrence_key='run',
        trigger_source='delegation',
        scheduled_for=None,
        action_type='agent',
        action_spec=spec.model_dump(),
        agent_creator='schedule:plugin:installation',
    )
    event = assignment_event(task, spec)
    ctx = await projected(event, {'_isolated_schedule': task})
    ctx['input']['attachments'] = [{'ref': 'att-1', 'name': 'orders.xlsx'}]
    frame = start(ctx)
    prompt = frame['prompt']
    assert 'Internal assignment' in prompt and 'Do not address or notify' in prompt and '[NO_REPLY]' not in prompt
    assert prompt.count('private assignment') == prompt.count('transient reference') == 1
    assert frame['attachments'] == [{'ref': 'att-1', 'name': 'orders.xlsx'}]
    assert 'private-input' not in json.dumps(frame)

    event.data['instruction'] = 'forged assignment'
    refused = await projected(event, {'_isolated_schedule': task})
    assert refused['context']['scheduled_task'] is None
    refused['input'] = ctx['input']
    with pytest.raises(RunnerExecutionError, match='invalid scheduled task'):
        start(refused)
    del refused['context']['scheduled_task']
    with pytest.raises(RunnerExecutionError, match='invalid scheduled task'):
        start(refused)
    ctx['trigger']['source'] = 'platform'
    with pytest.raises(RunnerExecutionError, match='invalid scheduled task'):
        start(ctx)
