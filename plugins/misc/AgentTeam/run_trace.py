"""Read-only projections of Core events for a single board attempt."""

from hashlib import sha256
import re

from coordination import attempts


def _unpack(response):
    if not response.get('ok'):
        raise ValueError('Trace unavailable. Check Agent run permissions and retention.')
    return response['result']


def _attempt(board, ref):
    if isinstance(ref, str) and ref:
        for card in board['cards']:
            for attempt in attempts(card):
                if attempt['ref'] == ref and not attempt.get('workflow'):
                    return attempt
    raise ValueError('Agent attempt unavailable.')


def _event(item):
    # Never forward the result payload, prompts, tool arguments, logs, or raw errors.
    kind = item.get('type')
    if kind not in {
        'tool.call.started',
        'tool.call.completed',
        'message.delta',
        'message.completed',
        'run.progress',
        'run.completed',
        'run.failed',
        'run.cancelled',
        'state.updated',
        'action.requested',
        'processor.log',
    }:
        kind = 'other'
    event = {'seq': item['sequence'], 'type': kind, 'at': item.get('created_at')}
    data = item.get('data') or {}
    if not isinstance(data, dict):
        return event
    if kind.startswith('tool.'):
        name, key = data.get('tool_name'), data.get('tool_call_id')
        if isinstance(name, str) and re.fullmatch(r'[\w.:/-]{1,140}', name):
            event['name'] = name
        if isinstance(key, str) and key:
            event['call'] = sha256(key.encode()).hexdigest()[:20]
        event['failed'] = bool(data.get('error'))
    if kind == 'run.progress':
        progress = data.get('progress')
        if type(progress) in (int, float) and 0 <= progress <= 100:
            event['progress'] = progress
        stage = data.get('stage')
        if stage in ('prepare', 'plan', 'work', 'review', 'followup', 'summarize', 'finalize'):
            event['stage'] = stage
    return event


async def read_trace(board, body, runs):
    if not isinstance(body, dict) or set(body) - {'ref', 'after'}:
        raise ValueError('Expected an attempt reference and an optional cursor.')
    attempt = _attempt(board, body.get('ref'))
    after = body.get('after')
    if after is not None and (type(after) is not int or not 0 <= after < 2**63):
        raise ValueError('Invalid cursor.')
    active = attempt['status'] in ('submitting', 'queued', 'running')
    empty = {'items': [], 'active': active, 'status': attempt['status'], 'has_more': False}
    if attempt.get('delegated'):
        # Private dispatches are visible only through their installation's receipt.
        return {**empty, 'id': attempt.get('agent_run')}
    if not attempt.get('run'):
        return empty
    processor = attempt['member']['id']
    event_id = 'schedule:' + attempt['run']
    identity = attempt.get('agent_run')
    if not identity:
        # Live runs and pre-fix receipts lack the final link. Never infer it from timing.
        before = None
        for _ in range(3):
            page = _unpack(await runs.list(processor_id=processor, before_id=before))
            identity = next((r['run_id'] for r in page['items'] if r.get('event_id') == event_id), None)
            before = page.get('next_cursor')
            if identity or not page.get('has_more') or not before:
                break
        if not identity:
            return empty

    result = _unpack(await runs.events(processor_id=processor, run_id=identity, after_sequence=after))
    run = result['run']
    if run.get('run_id') != identity or run.get('agent_id') != processor or run.get('event_id') != event_id:
        raise ValueError('Agent attempt unavailable.')
    usage = run.get('usage') or {}
    return {
        **empty,
        'id': identity,
        'started': run.get('started_at_ms'),
        'finished': run.get('finished_at_ms'),
        'status': run.get('status') or attempt['status'],
        'active': active and not run.get('finished_at_ms'),
        'usage': {
            key: usage[key]
            for key in ('prompt_tokens', 'completion_tokens', 'total_tokens')
            if isinstance(usage, dict) and type(usage.get(key)) is int and usage[key] >= 0
        },
        'items': [_event(item) for item in result['items']],
        'has_more': bool(result.get('has_more')),
    }
