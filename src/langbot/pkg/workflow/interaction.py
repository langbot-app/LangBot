"""Ask the person behind an event with the platform's own buttons and forms, and wait."""

import contextlib
import uuid

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

MAX_WAIT_SECONDS = 24 * 60 * 60
FIELD_TYPES = {'text': 'text', 'number': 'number', 'boolean': 'boolean', 'choice': 'select', 'list': 'textarea'}


def form_fields(rows) -> list[dict]:
    fields = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get('key'):
            continue
        field = {
            'id': str(row['key']),
            'label': str(row.get('description') or row['key']),
            'type': FIELD_TYPES.get(row.get('type', 'text'), 'text'),
            'required': bool(row.get('required')),
        }
        if field['type'] == 'select':
            options = row.get('options')
            options = (
                options
                if isinstance(options, list)
                else str(options or '').replace('，', ',').replace(',', '\n').splitlines()
            )
            field['options'] = [{'value': text, 'label': text} for text in (str(o).strip() for o in options) if text]
        fields.append(field)
    return fields


def transcript(text, actions) -> MessageChain:
    labels = ' / '.join(action['label'] for action in actions)
    return MessageChain([Plain(text=f'{text}\n[{labels}]' if labels else text)])


async def ask(ap, runtime, *, text, actions, fields, seconds, responders, step_id) -> dict:
    """Returns whether it was answered, the chosen action and the filled fields."""
    if not actions and not fields:
        raise ValueError('Give at least one choice or field')
    session = runtime.platform_session or {}
    authorization = dict(session.get('authorization') or {})
    context = authorization.get('platform_context') or {}
    delivery = context.get('delivery') or {}
    target = delivery.get('reply_target') or {}
    if not target.get('target_type') or not target.get('target_id'):
        raise ValueError('There is nobody to ask here')
    if (delivery.get('platform_capabilities') or {}).get('debug_mock') is True:
        if runtime.ask_tester is not None:
            # An interactive test run shows the buttons or form and waits for the tester.
            runtime.replies.append(transcript(text, []))
            title, _, description = text.partition('\n')
            request = {
                'interaction_id': f'{step_id[:80]}-{uuid.uuid4().hex}',
                'kind': 'choice' if actions else 'form',
                'title': title[:1000],
                'description': description.strip()[:10000] or None,
                'fields': fields,
                'actions': actions,
            }
            async with contextlib.AsyncExitStack() as waiting:
                if runtime.pause is not None:
                    await waiting.enter_async_context(runtime.pause())
                return await runtime.ask_tester(request, seconds)
        # Otherwise a test run goes on as if the first choice was taken.
        runtime.replies.append(transcript(text, actions))
        first = actions[0] if actions else {}
        return {
            'answered': True,
            'action_id': first.get('id'),
            'values': {field['id']: field['options'][0]['value'] if field.get('options') else None for field in fields},
            'simulated': True,
        }
    runtime.replies.append(transcript(text, actions))
    bot_id = authorization.get('bot_id')
    bot = await ap.platform_mgr.get_bot_by_uuid(runtime.execution_context, bot_id) if bot_id else None
    if bot is None:
        raise ValueError('The bot is not running')
    if not (context.get('actor') or {}).get('actor_id'):
        responders = 'any'
    authorization.update(
        binding_id=f'workflow:{runtime.workflow_uuid}',
        processor_type='workflow',
        processor_id=runtime.workflow_uuid,
        workspace_id=runtime.execution_context.workspace_uuid,
        interactions_enabled=True,
        interactions_authorized=True,
    )
    session = {'run_id': runtime.run_id, 'runner_id': 'workflow', 'authorization': authorization}
    title, _, description = text.partition('\n')

    async def request(some_fields):
        return await ap.agent_run_orchestrator.interaction_manager.request_interaction(
            session=session,
            adapter=bot.adapter,
            request_payload={
                'interaction_id': f'{step_id[:80]}-{uuid.uuid4().hex}',
                'kind': 'choice' if actions else 'form',
                'title': title[:1000],
                'description': description.strip()[:10000] or None,
                'fields': some_fields,
                'actions': actions,
                'fallback_text': text[:20000],
            },
            timeout=seconds,
            on_unsupported='degrade',
            responders=responders,
        )

    async with contextlib.AsyncExitStack() as waiting:
        for free in filter(None, (runtime.idle, runtime.pause)):
            await waiting.enter_async_context(free())
        result = await request(fields)
        if result.get('unsupported') and len(fields) > 1:
            # No forms on this platform: ask for one thing at a time.
            values = {}
            for field in fields:
                result = await request([field])
                if result.get('unsupported') or result.get('status') != 'submitted':
                    break
                values.update((result.get('submission') or {}).get('values') or {})
            result = {**result, 'submission': {'values': values}}
    if result.get('unsupported'):
        raise ValueError('This platform cannot ask questions like this')
    submission = result.get('submission') or {}
    return {
        'answered': result.get('status') == 'submitted',
        'action_id': submission.get('action_id'),
        'values': submission.get('values') or {},
    }
