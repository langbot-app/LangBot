import json
import random
import shlex
from datetime import datetime, timedelta, timezone
from textwrap import indent

import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
from langbot_plugin.box.models import BoxExecutionStatus

from ..entity.persistence.monitoring import MonitoringMessage
from ..i18n import t
from .values import yes_no

MAX_HISTORY = 1000


def draw(config, now):
    mode = config['mode']
    if mode == 'number':
        return random.randint(int(config['min']), int(config['max']))
    if mode not in ('pick', 'seeded_pick'):
        raise ValueError('Unknown random mode')
    items = config['items']
    if not isinstance(items, list) or not items:
        raise ValueError('Provide at least one random item')
    generator = random.Random(f'{now.date()}:{config["seed"]}') if mode == 'seeded_pick' else random.SystemRandom()
    return generator.choices(items, weights=config.get('weights'), k=1)[0]


async def code(config, ap, runtime):
    box = getattr(ap, 'box_service', None)
    if not box or not box.available:
        raise ValueError('Box runtime is unavailable')
    program = (
        'import json, sys\ndef main(inputs):\n'
        + indent(config['code'], '    ')
        + '\nprint(json.dumps(main(json.loads(sys.argv[1])),allow_nan=False))'
    )
    scope = getattr(runtime, 'sandbox_scope', None)
    result = await box.execute_in_context(
        runtime.execution_context,
        {
            'timeout_sec': 10,
            'cmd': shlex.join(['python3', '-c', program, json.dumps(config.get('inputs', {}))]),
        },
        **({'shared_sandbox': scope} if scope is not None else {'ephemeral': True}),
    )
    if not result.ok:
        if diagnostic := result.stderr.strip():
            raise ValueError(diagnostic)
        if result.status == BoxExecutionStatus.TIMED_OUT:
            raise ValueError(t('Box execution timed out'))
        if result.exit_code is not None:
            raise ValueError(t('Box execution failed with exit code {code}', code=result.exit_code))
        raise ValueError(t('Box execution failed'))
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError('Code must return a JSON object')
    return value


PART_LABELS = {'Image': '[Image]', 'Voice': '[Voice]', 'File': '[File]', 'Face': '[Emoji]', 'Forward': '[Forward]'}


def message_text(content):
    """A recorded message, usually a JSON message chain, as plain text."""
    try:
        parts = json.loads(content) if isinstance(content, str) else content
    except ValueError:
        return str(content)
    if isinstance(parts, dict):
        parts = parts.get('content', parts)
    if isinstance(parts, str):
        return parts
    if not isinstance(parts, list):
        return str(content)
    texts = []
    for part in parts:
        kind = part.get('type') if isinstance(part, dict) else None
        if kind in ('Plain', 'text'):
            texts.append(str(part.get('text') or ''))
        elif kind and kind not in ('Source', 'Quote', 'At', 'AtAll'):
            texts.append(PART_LABELS.get(kind, f'[{kind}]'))
    return ''.join(texts).strip()


async def history(config, ap, runtime):
    from ..persistence.session_summary_contract import build_monitoring_session_id

    if getattr(runtime, 'test_history', None) is not None:
        messages = [
            {
                'role': item['role'],
                'sender_name': 'AI' if item['role'] == 'bot' else 'User',
                'text': item['text'],
                'time': item['time'],
            }
            for item in runtime.test_history[-int(config.get('limit', 200)) :]
        ]
        return history_outputs(messages)
    context = runtime.execution_context
    if not context.bot_uuid or not runtime.session_id:
        raise ValueError('History requires a bot conversation')
    kind, _, chat = runtime.session_id.partition('_')
    if config.get('scope') == 'group' and kind != 'group':
        raise ValueError('Group history requires a group conversation')
    model = MonitoringMessage
    if config.get('scope') == 'group':
        members = f'groupmember_{len(chat)}_{chat}_'
        where = sa.or_(model.session_id == runtime.session_id, model.session_id.startswith(members, autoescape=True))
    else:
        where = model.session_id == build_monitoring_session_id(kind, chat, runtime.user_id or None)
    query = sa.select(model.timestamp, model.user_name, model.role, model.message_content).where(
        model.workspace_uuid == context.workspace_uuid, model.bot_id == context.bot_uuid, where
    )
    if 'since_hours' in config:
        query = query.where(
            model.timestamp
            >= datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=float(config['since_hours']))
        )
    limit = int(config.get('limit', 200))
    if not 1 <= limit <= MAX_HISTORY:
        raise ValueError(f'History limit must be between 1 and {MAX_HISTORY}')
    rows = (
        await ap.persistence_mgr.execute_async(query.order_by(model.timestamp.desc(), model.id.desc()).limit(limit))
    ).all()
    messages = [
        {
            'role': 'bot' if row.role == 'assistant' else 'user',
            'sender_name': 'AI' if row.role == 'assistant' else row.user_name or 'User',
            'text': message_text(row.message_content),
            'time': row.timestamp.isoformat(),
        }
        for row in reversed(rows)
    ]
    return history_outputs([item for item in messages if item['text']])


def history_outputs(messages):
    return {
        'messages': messages,
        'text': '\n'.join(f'{item["sender_name"]}: {item["text"]}' for item in messages),
        'count': len(messages),
    }


MEDIA_PREFIX = '/api/v1/files/media/'


async def media_bytes(ap, ref):
    """Load a cached media reference (`/api/v1/files/media/<file>`) as bytes and MIME type."""
    if not isinstance(ref, str) or not ref.startswith(MEDIA_PREFIX):
        raise ValueError('Expected a voice or image from an earlier step')
    media = await ap.storage_mgr.media_cache.get_media(ref.rsplit('/', 1)[1])
    if media is None:
        raise ValueError('The media file is no longer available')
    return media


async def save_media(ap, data, mime):
    _, key, _ = await ap.storage_mgr.media_cache.save_media(data, mime)
    return MEDIA_PREFIX + key.rsplit('/', 1)[1]


async def tts(config, ap, runtime):
    model = await ap.model_mgr.get_tts_model_by_uuid(runtime.execution_context, config['model_uuid'])
    if model is None:
        raise ValueError('Text-to-speech model not found')
    text = str(config.get('text') or '').strip()
    if not text:
        raise ValueError('Nothing to read aloud')
    extra = dict(getattr(model, 'extra_args', None) or getattr(model.model_entity, 'extra_args', None) or {})
    extra = {'response_format': 'mp3', **({'voice': extra['voice']} if extra.get('voice') else {})}
    if config.get('voice'):
        extra['voice'] = config['voice']
    audio, mime = await model.provider.invoke_tts(
        model=model, text=text, extra_args=extra, execution_context=model.execution_context
    )
    return {'voice': await save_media(ap, audio, mime)}


async def asr(config, ap, runtime):
    from ..utils import audio as audio_utils

    model = await ap.model_mgr.get_asr_model_by_uuid(runtime.execution_context, config['model_uuid'])
    if model is None:
        raise ValueError('Speech-to-text model not found')
    audio, mime = await media_bytes(ap, config.get('voice'))
    source = audio_utils.detect_audio_format(audio)
    target = source if source in ('wav', 'mp3', 'ogg', 'm4a', 'flac') else 'wav'
    if source != target:
        if not audio_utils.is_ffmpeg_available():
            raise ValueError(f'Cannot convert {source} audio without ffmpeg')
        audio = await audio_utils.transcode_audio(audio, target, source)
    text = await model.provider.invoke_asr(
        model=model, audio=audio, mime=f'audio/{target}', execution_context=model.execution_context
    )
    return {'text': (text or '').strip()}


# Standard APIs outside the Agent platform tool catalog, with each parameter's
# type. Catalog tools (event_* and platform_*) run through execute_platform_tool.
CHAT = ('chat_type', 'chat_id', 'message_id')
PLATFORM_APIS = {
    'edit_message': (*CHAT, 'new_content:chain'),
    'delete_message': CHAT,
    'forward_message': ('from_chat_type', 'from_chat_id', 'message_id', 'to_chat_type', 'to_chat_id'),
    'get_message': CHAT,
    'get_group_info': ('group_id',),
    'get_group_list': (),
    'get_group_member_list': ('group_id',),
    'get_group_member_info': ('group_id', 'user_id'),
    'set_group_name': ('group_id', 'name'),
    'mute_member': ('group_id', 'user_id', 'duration:int'),
    'unmute_member': ('group_id', 'user_id'),
    'kick_member': ('group_id', 'user_id'),
    'leave_group': ('group_id',),
    'get_user_info': ('user_id',),
    'get_friend_list': (),
    'approve_friend_request': ('request_id', 'approve:bool', 'remark:optional'),
    'approve_group_invite': ('request_id', 'approve:bool'),
    'upload_file': ('file_data:media', 'filename'),
    'get_file_url': ('file_id',),
    'call_platform_api': ('action', 'params:dict'),
}
# Messages go out through the reply/send steps so the bot's output policy applies.
STEP_ONLY_TOOLS = {'event_reply', 'platform_send_message', 'request_interaction'}


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _boolean(name, value):
    """Parse an explicit yes/no scalar; refuse anything that does not read as one."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        word = value.strip().casefold()
        if name == 'approve' and word == 'reject':
            return False
        result = yes_no(word)
    elif isinstance(value, (int, float)) and value in (0, 1):
        result = bool(value)
    else:
        result = None
    if result is None:
        raise ValueError(f'{name} must be yes or no')
    return result


def _required_boolean(name, value):
    if _blank(value):
        raise ValueError(f'{name} is required')
    return _boolean(name, value)


def _validate_platform_booleans(action, raw):
    for spec in PLATFORM_APIS[action]:
        name, _, kind = spec.partition(':')
        if kind == 'bool':
            _required_boolean(name, raw.get(name))


async def _platform_params(ap, action, raw):
    params = {}
    for spec in PLATFORM_APIS[action]:
        name, _, kind = spec.partition(':')
        value = raw.get(name)
        if kind == 'int':
            params[name] = int(value or 0)
        elif kind == 'bool':
            params[name] = _required_boolean(name, value)
        elif kind == 'optional':
            if value not in (None, ''):
                params[name] = str(value)
        elif kind == 'chain':
            params[name] = MessageChain([Plain(text=str(value or ''))])
        elif kind == 'media':
            params[name] = (await media_bytes(ap, value))[0]
        elif kind == 'dict':
            params[name] = value if isinstance(value, dict) else {}
        else:
            if value in (None, ''):
                raise ValueError(f'{name} is required')
            params[name] = str(value)
    return params


def _tool_params(definition, raw):
    """Coerce rendered template strings to the tool schema; drop empty optional values."""
    properties = definition.parameters.get('properties') or {}
    required = set(definition.parameters.get('required') or [])
    params = {}
    for name, field in properties.items():
        value = raw.get(name)
        kind = field.get('type')
        if kind == 'boolean':
            if _blank(value):
                if name in required:
                    raise ValueError(f'{name} is required')
                continue
            params[name] = _boolean(name, value)
        elif value in (None, '') and name not in required:
            continue
        elif kind == 'integer':
            params[name] = int(value or 0)
        elif value is not None:
            params[name] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return params


def platform_session(*, bot_uuid=None, context=None, run_id=''):
    """A run session shaped like the Agent one, so platform tools bind the same event targets."""
    return {
        'run_id': run_id,
        'authorization': {
            'bot_id': bot_uuid,
            'processor_type': 'workflow',
            'platform_context': context or {},
        },
    }


def check_event_action(definition, context):
    """Event actions act on what the event is about, so it must be such an event."""
    from fnmatch import fnmatchcase

    event_type = context.get('event_type')
    if not event_type:
        raise ValueError('This action needs the event that started the workflow')
    if not any(fnmatchcase(event_type, pattern) for pattern in definition.event_patterns):
        raise ValueError(f'{event_type} does not offer this action')
    target = (context.get('delivery') or {}).get('reply_target') or {}
    subject = context.get('subject') or {}
    actor = (context.get('actor') or {}).get('actor_id')
    group = target.get('group_id') or (subject.get('subject_id') if subject.get('subject_type') == 'group' else None)
    chat = target.get('target_type') and target.get('target_id')
    available = {
        'reply_target': chat,
        'current_message': chat and target.get('message_id'),
        'actor': actor,
        'group': group,
        'group_actor': group and actor,
        'request': (context.get('data') or {}).get('request_id'),
    }
    if definition.binding and not available.get(definition.binding):
        missing = {
            'reply_target': 'a conversation',
            'current_message': 'a message',
            'actor': 'a user',
            'group': 'a group',
            'group_actor': 'a group member',
            'request': 'a request',
        }
        raise ValueError(f'This event has no {missing[definition.binding].split(" ", 1)[1]} to act on')


async def platform(config, ap, runtime, call):
    from ..agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME, execute_platform_tool

    action = config['action']
    raw = dict(config.get('params') or {})
    session = getattr(runtime, 'platform_session', None) or platform_session(
        bot_uuid=runtime.execution_context.bot_uuid
    )
    context = session['authorization']['platform_context']
    mock = ((context.get('delivery') or {}).get('platform_capabilities') or {}).get('debug_mock') is True
    definition = PLATFORM_TOOLS_BY_NAME.get(action)
    if definition is not None:
        if action in STEP_ONLY_TOOLS:
            raise ValueError('Use the reply or send step to send messages')
        if definition.scope == 'platform' and config.get('bot_uuid') and not mock:
            session = {**session, 'authorization': {**session['authorization'], 'bot_id': config['bot_uuid']}}
        if definition.scope == 'event':
            check_event_action(definition, context)
        result = await execute_platform_tool(
            ap, runtime.execution_context, session, action, _tool_params(definition, raw)
        )
        if mock:
            if result.get('error'):
                raise ValueError(str(result['error']))
            # Same shape as on a real platform, so later steps can be tested.
            return {'result': result.get('result'), 'simulated': True, 'parameters': result.get('parameters')}
        return {'result': result}
    if action not in PLATFORM_APIS:
        raise ValueError(f'{action} cannot be called from a workflow')
    if mock:
        _validate_platform_booleans(action, raw)
        return {'result': None, 'simulated': True, 'parameters': raw}
    bot_uuid = config.get('bot_uuid') or session['authorization'].get('bot_id')
    if not bot_uuid:
        raise ValueError('Choose the bot that performs this action')
    result = await call(ap, runtime.execution_context, bot_uuid, action, await _platform_params(ap, action, raw))
    return {'result': result}
