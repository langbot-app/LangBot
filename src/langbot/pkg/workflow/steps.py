"""Execute one rendered step of a workflow."""

import asyncio
import base64
import contextlib
import json
import operator

import aiohttp
import regex
from langbot_plugin.api.entities.builtin.platform.message import At, Image, MessageChain, Plain, Voice

from ..utils.outbound_url import assert_safe_outbound_url
from . import access, structured
from .memory import expiry
from .values import convert, is_empty, number, same, transform, yes_no
from .values import text as as_text

THINKING = regex.compile(r'<think>.*?</think>', regex.S)
API_STEPS = {
    'agent',
    'agent_receipt',
    'call',
    'tool',
    'operation',
    'code',
    'knowledge',
    'history',
    'tts',
    'asr',
    'platform',
    'table',
}
MAX_LOOP_ITEMS = 500
NUMBER_OPS = {'gt': operator.gt, 'gte': operator.ge, 'lt': operator.lt, 'lte': operator.le}


def matches(rule, diagnostics, location):
    value, other, op = rule.get('left'), rule.get('right', ''), rule['op']
    if op in NUMBER_OPS:
        a, b = number(value), number(other)
        return a is not None and b is not None and NUMBER_OPS[op](a, b)
    if op in ('count_gte', 'count_lte'):
        size = 0 if is_empty(value) else len(value) if isinstance(value, (list, dict, str)) else 1
        limit = number(other)
        return limit is not None and (size >= limit if op == 'count_gte' else size <= limit)
    if op in ('is_true', 'is_false'):
        return yes_no(value) is (op == 'is_true')
    if op in ('is_empty', 'not_empty'):
        return is_empty(value) == (op == 'is_empty')
    if op in ('equals', 'not_equals'):
        return same(value, other) == (op == 'equals')
    if op in ('contains', 'not_contains') and isinstance(value, (list, dict)):
        return any(same(item, other) for item in value) == (op == 'contains')
    left, right = as_text(value), as_text(other)
    if op == 'regex':
        if len(left) > 10_000:
            diagnostics.append(f'{location}: regex input exceeds 10000 characters')
            return False
        try:
            return regex.search(right, left, timeout=0.1) is not None
        except TimeoutError:
            diagnostics.append(f'{location}: regex match timed out')
        except regex.error as exc:
            diagnostics.append(f'{location}: invalid regex: {exc}')
        return False
    return {
        'contains': right in left,
        'not_contains': right not in left,
        'starts_with': left.startswith(right),
        'ends_with': left.endswith(right),
    }[op]


async def request(config):
    url = await asyncio.to_thread(assert_safe_outbound_url, config['url'])
    timeout = aiohttp.ClientTimeout(total=min(30, max(1, float(config.get('timeout', 30)))))
    headers = {item['key']: item['value'] for item in config.get('headers', [])}
    async with aiohttp.ClientSession(timeout=timeout) as client:
        async with client.request(
            config.get('method', 'GET'), url, headers=headers, data=config.get('body'), allow_redirects=False
        ) as response:
            body = await response.text()
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
            result = {'status': response.status, 'body': body, 'json': parsed}
            if not 200 <= response.status < 300:
                result['error'] = f'HTTP {response.status} {response.reason or ""}'.strip()
            return result


async def model_text(ap, runtime, config, conversation, *, remove_think=False):
    level = config.get('reasoning')
    result = await access.invoke(
        ap,
        runtime,
        'invoke_llm',
        {
            'llm_model_uuid': config['model_uuid'],
            'messages': conversation,
            'extra_args': {key: config[key] for key in ('temperature', 'max_tokens') if config.get(key) is not None},
            'reasoning_level': level if level and level != 'provider_default' else None,
            'remove_think': remove_think,
        },
    )
    content = result['message'].get('content')
    if isinstance(content, str):
        return content
    return ''.join(part if isinstance(part, str) else str((part or {}).get('text') or '') for part in content or [])


async def via_api(kind, step_id, config, message, ap, runtime, *, seq=0, loop_path=None):
    """Steps that are one operation of the Execution API."""

    async def api(action, payload):
        return await access.invoke(ap, runtime, action, payload, message=message)

    if kind == 'agent':
        fields = [field for field in config.get('fields') or [] if isinstance(field, dict)]
        text = config.get('input') or message.get('text') or ''
        if not text.strip():
            raise ValueError('There is nothing to ask the Agent')
        if fields:
            text += '\n\n' + structured.instructions(fields)
        result = await api(
            'run_agent',
            {
                'agent': config.get('agent') or {},
                'text': text,
                # Structured answers are data for later steps, not something to send.
                'deliver': config.get('deliver') == 'reply' and not fields,
                'use_history': config.get('use_history', True),
                'step_id': step_id,
            },
        )
        if not fields:
            return {'text': result['text']}
        answer = THINKING.sub('', result['text']).strip()
        return {'text': answer, **structured.parse(answer, fields)}
    if kind == 'agent_receipt':
        return await api(
            'agent_receipt',
            {
                'request_id': config.get('request_id', ''),
                'action': config.get('action', 'query'),
            },
        )
    if kind == 'call' and config.get('deliver') == 'dispatch':
        if config['target_type'] != 'agent':
            raise ValueError('Only a saved Agent can be dispatched')
        ids = config.get('artifact_ids', [])
        if ids is None:
            ids = []
        if isinstance(ids, str):
            ids = [item.strip() for item in ids.split(',') if item.strip()]
        return await api(
            'dispatch_agent',
            {
                'target_uuid': config['target_uuid'],
                'text': config.get('text') or message.get('text') or '',
                'artifact_ids': ids,
                'step_id': step_id,
                'seq': seq,
                'loop_path': loop_path or [],
            },
        )
    if kind == 'call':
        return await api(
            'run_processor',
            {
                'target_type': config['target_type'],
                'target_uuid': config['target_uuid'],
                'text': config.get('text') or message.get('text') or '',
                'deliver': config.get('deliver', 'reply') == 'reply',
                'step_id': step_id,
            },
        )
    if kind == 'table':
        payload = {
            key: config[key]
            for key in ('table', 'action', 'values', 'filters', 'row_id', 'order_by')
            if config.get(key)
        }
        if config.get('descending') is not None:
            payload['descending'] = yes_no(config['descending']) is True
        if config.get('limit') not in (None, ''):
            payload['limit'] = int(number(config['limit']) or 0) or None
        return await api('data_table', payload)
    if kind in ('tool', 'operation'):
        from . import agents

        return await getattr(agents, kind)(step_id, config, message, ap, runtime)
    if kind == 'code':
        return (await api('run_code', {'code': config['code'], 'inputs': config.get('inputs') or {}}))['result']
    if kind == 'knowledge':
        limit = int(config.get('top_k', 5))
        if limit < 1:
            raise ValueError('top_k must be positive')
        found = await api(
            'retrieve_knowledge', {'kb_id': config['kb_uuid'], 'query_text': config['query'], 'top_k': limit}
        )
        chunks = [
            {
                'id': entry['id'],
                'text': '\n'.join(
                    part['text'] for part in entry['content'] if part.get('type') == 'text' and part.get('text')
                ),
            }
            for entry in found['results'][:limit]
        ]
        return {'chunks': chunks, 'text': '\n'.join(chunk['text'] for chunk in chunks)}
    if kind == 'history':
        payload = {'scope': config.get('scope') or 'conversation', 'limit': int(config.get('limit', 200))}
        if 'since_hours' in config:
            payload['since_hours'] = float(config['since_hours'])
        return await api('conversation_messages', payload)
    if kind == 'tts':
        text = str(config.get('text') or '').strip()
        if not text:
            raise ValueError('Nothing to read aloud')
        return await api(
            'invoke_tts', {'tts_model_uuid': config['model_uuid'], 'text': text, 'voice': config.get('voice') or ''}
        )
    if kind == 'asr':
        if not config.get('voice') or not isinstance(config['voice'], str):
            raise ValueError('Expected a voice or image from an earlier step')
        return await api('invoke_asr', {'asr_model_uuid': config['model_uuid'], 'voice': config['voice']})
    return await api(
        'call_platform_api',
        {
            'bot_uuid': config.get('bot_uuid') or '',
            'action': config['action'],
            'params': dict(config.get('params') or {}),
        },
    )


def loop_items(value, limit=None):
    """What a loop goes through: a list, the lines or JSON list of a text, or a number of times."""
    cap = max(1, min(MAX_LOOP_ITEMS, int(number(limit) or 100)))
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith('['):
            try:
                value = json.loads(stripped)
            except ValueError:
                pass
        if isinstance(value, str):
            count = number(stripped)
            if count is not None and float(count).is_integer() and '\n' not in stripped:
                value = int(count)
            else:
                value = [line.strip() for line in stripped.splitlines() if line.strip()]
    if isinstance(value, bool) or value is None:
        raise ValueError('A loop goes through a list, lines of text or a number of times')
    if isinstance(value, (int, float)):
        if value < 0 or not float(value).is_integer():
            raise ValueError('A loop runs a whole number of times')
        return list(range(1, min(int(value), cap) + 1))
    if isinstance(value, dict):
        value = [{'key': key, 'value': item} for key, item in value.items()]
    if not isinstance(value, list):
        raise ValueError('A loop goes through a list, lines of text or a number of times')
    return value[:cap]


async def run_step(
    kind,
    config,
    message,
    *,
    ap,
    runtime,
    memory,
    save_memory,
    history,
    now=None,
    words=None,
    step_id='',
    seq=0,
    loop_path=None,
):
    from . import operations

    if kind in API_STEPS:
        return await via_api(kind, step_id, config, message, ap, runtime, seq=seq, loop_path=loop_path), None
    if kind == 'convert':
        args = {key: config[key] for key in ('mode', 'input', 'template', 'width', 'data') if key in config}
        response = await access.invoke(
            ap,
            runtime,
            'call_application_operation',
            {'operation_id': 'render.convert', 'arguments': args},
            message=message,
        )
        if not response['ok']:
            raise ValueError(response['error']['message'])
        return response['result'], None
    if kind == 'random':
        return {'value': operations.draw(config, now)}, None
    if kind == 'loop':
        items = loop_items(config.get('items'), config.get('limit'))
        first = items[0] if items else None
        return {'item': first, 'index': 0 if items else None, 'count': len(items), 'items': items, 'results': []}, (
            'each' if items else 'else'
        )
    if kind == 'delay':
        from .graph import DELAY_UNITS, MAX_DELAY_SECONDS

        amount = number(config.get('amount'))
        unit = DELAY_UNITS.get(config.get('unit') or 'minutes')
        if amount is None or unit is None or not 0 < amount * unit <= MAX_DELAY_SECONDS:
            raise ValueError('A delay is more than 0 and at most 24 hours')
        seconds = amount * unit
        if getattr(runtime, 'simulate', False):
            # A test run shows the wait without waiting.
            return {'waited': seconds, 'simulated': True}, None
        # Like a question waiting for an answer, the wait frees the bot and the conversation.
        async with contextlib.AsyncExitStack() as waiting:
            for free in filter(None, (getattr(runtime, 'idle', None), getattr(runtime, 'pause', None))):
                await waiting.enter_async_context(free())
            await asyncio.sleep(seconds)
        return {'waited': seconds}, None
    if kind == 'start':
        return message, None
    if kind == 'llm':
        conversation = list(history[-20:]) if config.get('use_history', True) else []
        content = config['prompt']
        if config.get('use_images') and message.get('images'):
            content = [{'type': 'text', 'text': config['prompt']}]
            for url in message['images']:
                if url.startswith('/api/v1/files/media/'):
                    media = await ap.storage_mgr.media_cache.get_media(url.rsplit('/', 1)[1])
                    if media is None:
                        raise ValueError('Workflow image reference is no longer available')
                    data, mime = media
                    url = f'data:{mime};base64,{base64.b64encode(data).decode("ascii")}'
                else:
                    await asyncio.to_thread(assert_safe_outbound_url, url)
                content.append({'type': 'image_url', 'image_url': {'url': url}})
        conversation.append({'role': 'user', 'content': content})
        text = await model_text(ap, runtime, config, conversation, remove_think=config.get('remove_think') is True)
        # Some providers leave the tags in however they are asked.
        return {'text': THINKING.sub('', text).strip() if config.get('remove_think') is True else text}, None
    if kind in ('classify', 'extract'):
        text = config.get('input') or message['text']
        if kind == 'classify':
            prompt = (
                'Return only the matching category ID, or else. Categories: '
                + json.dumps(config['categories'], ensure_ascii=False)
                + '\n'
                + config.get('instruction', '')
            )
        else:
            prompt = structured.instructions(config['fields'])
            if config.get('instruction'):
                prompt = f'{config["instruction"]}\n\n{prompt}'
        response = await model_text(
            ap,
            runtime,
            config,
            [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': text}],
            remove_think=True,
        )
        response = THINKING.sub('', response)
        if kind == 'extract':
            return structured.parse(response, config['fields']), None
        answer = response.strip().strip('`"\'').strip().casefold()
        for category in config['categories']:
            if answer in (category['id'].casefold(), category['label'].strip().casefold()):
                return {'category': category['label']}, category['id']
        return {'category': 'else'}, 'else'
    if kind == 'condition':
        diagnostics = []
        branch = label = 'else'
        for case in config['cases']:
            check = all if case.get('match', 'all') == 'all' else any
            if check(matches(rule, diagnostics, f'{case["id"]}.rules.{i}') for i, rule in enumerate(case['rules'])):
                branch = case['id']
                label = case.get('label') or branch
                break
        return {'matched': label, **({'error': '; '.join(diagnostics)} if diagnostics else {})}, branch
    if kind == 'set':
        # Named values of this run: branches that set the same name share it.
        items = [
            {'key': item['key'], 'value': convert(item.get('type', 'text'), item.get('value'), words)}
            for item in config['items']
        ]
        return await save_memory('run', items), None
    if kind == 'transform':
        return {'value': transform(config, now, words)}, None
    if kind == 'remember':
        values = await save_memory(config.get('scope', 'run'), config['items'], expiry(config.get('expires'), now))
        return {'value': values}, None
    if kind in ('reply', 'send'):
        parts = []
        for part in config.get('content', [{'type': 'text', 'text': config.get('text', '')}]):
            match part['type']:
                case 'text':
                    parts.append(Plain(text=part['text']))
                case 'at':
                    parts.append(At(target=part['user_id']))
                case 'image' | 'voice':
                    ref = part.get('ref') or part.get('url')
                    if (
                        part['type'] == 'image'
                        and isinstance(ref, str)
                        and ap.storage_mgr.is_scoped_object_key(ref, expected_owner_type='upload_image')
                    ):
                        data = await ap.storage_mgr.load_scoped_object_key(
                            runtime.execution_context, ref, expected_owner_type='upload_image'
                        )
                        parts.append(Image(base64=base64.b64encode(data).decode('ascii')))
                        continue
                    if isinstance(ref, str) and ref.startswith('/api/v1/files/media/'):
                        # Cached media (incoming files, synthesized speech) is embedded:
                        # adapters cannot fetch a relative LangBot URL.
                        from .operations import media_bytes

                        data, mime = await media_bytes(ap, ref)
                        encoded = f'data:{mime};base64,{base64.b64encode(data).decode("ascii")}'
                        parts.append(Image(base64=encoded) if part['type'] == 'image' else Voice(base64=encoded))
                        continue
                    await asyncio.to_thread(assert_safe_outbound_url, ref)
                    parts.append(Image(url=ref) if part['type'] == 'image' else Voice(url=ref))
                case _:
                    raise ValueError('Unknown workflow message part')
        chain = MessageChain(parts)
        parts = chain.model_dump(mode='json')
        if kind == 'reply':
            await access.invoke(
                ap,
                runtime,
                'reply_message',
                {'message_chain': parts, 'quote_origin': config.get('quote') is True},
            )
        else:
            await access.invoke(
                ap,
                runtime,
                'send_message',
                {
                    'bot_uuid': config.get('bot_uuid') or '',
                    'target_type': config['target_type'],
                    'target_id': str(config['target_id']),
                    'message_chain': parts,
                },
            )
        return {'sent': True}, None
    if kind == 'ask':
        from .interaction import form_fields

        form = config.get('mode') == 'form'
        options = [item for item in config.get('options') or [] if item.get('label')]
        result = await access.invoke(
            ap,
            runtime,
            'request_interaction',
            {
                'text': str(config['text']),
                'actions': []
                if form
                else [
                    {'id': item['id'], 'label': item['label'], 'style': item.get('style') or 'default'}
                    for item in options
                ],
                'fields': form_fields(config.get('fields')) if form else [],
                'timeout': 60 * min(1440, max(1, float(config.get('timeout') or 10))),
                'responders': 'any' if config.get('responders') == 'any' else 'actor',
                'step_id': step_id,
            },
            message=message,
        )
        if not result['answered']:
            return {'answer': '', 'answered': False}, 'else'
        if form:
            return {'answer': '', 'answered': True, **result['values']}, options[0]['id'] if options else 'else'
        chosen = next((item for item in options if item['id'] == result['action_id']), None)
        if chosen is None:
            raise ValueError('The answer is not one of the choices')
        return {'answer': chosen['label'], 'answered': True}, chosen['id']
    if kind == 'http':
        if getattr(runtime, 'simulate', False) and config.get('method', 'GET') != 'GET':
            # A test run reads from the outside but changes nothing there.
            return {'status': 200, 'body': '', 'json': None, 'simulated': True}, None
        return (
            await access.invoke(
                ap,
                runtime,
                'http_request',
                {
                    'url': config['url'],
                    'method': config.get('method') or 'GET',
                    'headers': config.get('headers') or [],
                    'body': config.get('body'),
                    'timeout': min(30, max(1, float(config.get('timeout') or 30))),
                },
            )
        ), None
    if kind == 'handoff':
        runtime.handoff = dict(config)
        return {}, None
    raise ValueError(f'Unknown workflow step: {kind}')
