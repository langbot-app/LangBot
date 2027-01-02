"""Project a live Host invocation onto the lbctl control channel."""

from __future__ import annotations

import contextlib
import hashlib
import json
import time
from urllib.parse import urlsplit

from langbot_plugin.api.entities.builtin.runner.context_access import ContextAccess
from langbot_plugin.api.entities.builtin.runner.turn_input import render_projected_turn
from pydantic import ValidationError

from ...pipeline.pool import get_query_execution_context
from ...entity.runtime_harness import HarnessSpec
from .errors import RunnerExecutionError
from .runtime_gateway import gateway_for
from .runtime_options import selection, supports_options
from .session_registry import get_session_registry


def remote_servers(raw):
    """Only transport remote MCP descriptors. Executables belong to the execution machine."""
    if not raw:
        return []
    servers = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(servers, list) or len(servers) > 32:
        raise ValueError('Expected a list of remote MCP servers')
    result = []
    for server in servers:
        if not isinstance(server, dict) or set(server) - {'name', 'url', 'headers', 'type'}:
            raise ValueError('Unsupported MCP server field')
        url = urlsplit(server.get('url') or '')
        if not url.hostname or url.scheme not in ('https', 'http') or url.username or url.password:
            raise ValueError('Expected a remote MCP URL')
        name, kind = server.get('name'), server.get('type', 'http')
        if not isinstance(name, str) or not name or kind not in ('http', 'sse'):
            raise ValueError('Invalid remote MCP server')
        headers = server.get('headers', [])
        if url.scheme == 'http' and (headers or url.query):
            raise ValueError('MCP headers and query parameters require HTTPS')
        if isinstance(headers, dict):
            headers = [{'name': k, 'value': v} for k, v in headers.items()]
        if not isinstance(headers, list) or any(
            not isinstance(item, dict)
            or set(item) != {'name', 'value'}
            or any(not isinstance(v, str) or '\r' in v or '\n' in v for v in item.values())
            for item in headers
        ):
            raise ValueError('Invalid MCP headers')
        result.append({'name': name, 'type': kind, 'url': server['url'], 'headers': headers})
    return result


def can_commit_outputs(session):
    """Advertise only the capability. Core retains the publication policy and recipient."""
    return bool(
        session['authorization']['available_apis'].get('run_outputs')
        and session['authorization']['available_apis'].get('output_commit') is True
        and getattr(session.get('execution_query'), '_output_publication', None)
    )


def listed_resources(session):
    """Never project the Host query, provider config, credentials or plugin settings."""
    auth = session['authorization']
    resources = auth['resources']
    fields = {
        'knowledge_bases': ('kb_id', 'kb_name', 'operations'),
        'tools': ('tool_name', 'tool_type', 'description', 'operations'),
        'skills': ('skill_name', 'display_name', 'description'),
        'workspace_operations': ('id', 'summary'),
    }
    listed = {
        key: [{field: item[field] for field in names if field in item} for item in resources.get(key, [])]
        for key, names in fields.items()
    }
    listed['output_reply'] = bool(auth['available_apis'].get('output_reply'))
    if can_commit_outputs(session):
        listed['output_commit'] = True
    return listed


def _turn_text(runner_id, context, run_id, has_attachments):
    """Use only the Host's verified projection, including explicit schedule rejection."""
    trigger = context.get('trigger') or {}
    event = context.get('event') or {}
    actor = context.get('actor') or {}
    scheduled = 'schedule.triggered' in (trigger.get('type'), event.get('event_type'))
    try:
        access = ContextAccess.model_validate(context.get('context') or {})
    except ValidationError:
        # Validation details can include the instruction or private reference text.
        raise RunnerExecutionError(runner_id, 'Invalid Host turn context') from None
    task = access.scheduled_task
    if scheduled or task is not None:
        if (
            task is None
            or trigger.get('type') != 'schedule.triggered'
            or event.get('event_type') != 'schedule.triggered'
            or trigger.get('source') != 'scheduler'
            or event.get('source') != 'scheduler'
            or actor.get('actor_type') != 'system'
            or actor.get('actor_id') != 'scheduler'
            or context.get('session_control') is not None
        ):
            raise RunnerExecutionError(runner_id, 'Missing or invalid scheduled task')
    data = context.get('input') or {}
    raw = data.get('text') or '\n'.join(c.get('text', '') for c in data.get('contents', ()) if c.get('type') == 'text')
    return render_projected_turn(
        raw, task=task, refs=access.turn_references, run_id=run_id, has_attachments=has_attachments
    )


def _start(descriptor, context, session):
    auth = session['authorization']
    config = context.get('config') or {}
    runtime_id = descriptor.plugin_name
    run_id = session['run_id']
    spec = descriptor.raw_manifest['harness_spec']
    scope = [
        auth.get(k)
        for k in (
            'workspace_id',
            'processor_type',
            'processor_id',
            'binding_id',
            'bot_id',
            'conversation_id',
            'thread_id',
            'actor_id',
        )
    ]
    scope.extend([runtime_id, spec['id']])
    options = selection(spec['id'], config.get('runtime-options', {}))
    if options:
        if not supports_options(HarnessSpec.model_validate(spec)):
            raise ValueError('This harness does not support runtime options')
        scope.append(options)
    if not auth.get('conversation_id') or config.get('reuse-session', True) is not True:
        scope.append(run_id)
    identity = hashlib.sha256(json.dumps(scope, separators=(',', ':')).encode()).hexdigest()
    parts = []
    prompt = config.get('session-prompt') or []
    if isinstance(prompt, str):
        parts.append(prompt)
    elif isinstance(prompt, list):
        for entry in prompt:
            if isinstance(entry, dict) and isinstance(entry.get('content'), str):
                parts.append(entry['content'])
    event = context.get('event') or {}
    parts.append(
        json.dumps(
            {
                'event': event.get('event_type'),
                'source': event.get('source'),
                'actor': context.get('actor'),
                'conversation': auth.get('conversation_id'),
            },
            ensure_ascii=False,
        )
    )
    data = context.get('input') or {}
    attachments = []
    if auth['available_apis'].get('input_attachments'):
        for attachment in data.get('attachments', ()):
            if attachment.get('ref'):
                attachments.append(
                    {
                        key: attachment[key]
                        for key in ('ref', 'name', 'size', 'mime_type')
                        if attachment.get(key) is not None
                    }
                )
    text = _turn_text(descriptor.id, context, run_id, bool(attachments))
    if text:
        parts.append(text)
    return {
        'run_id': run_id,
        'harness': spec,
        **({'runtime_options': options} if options else {}),
        'session_id': identity,
        'workspace_id': auth['workspace_id'],
        'agent_id': auth.get('processor_id') or '',
        'prompt': '\n\n'.join(parts),
        'attachments': attachments,
        **({'input_mode': 'on-demand'} if config.get('on-demand-inputs') is True else {}),
        'resources': listed_resources(session),
        'mcp_servers': remote_servers(config.get('mcp-servers-json')),
    }


async def invoke_runtime(ap, descriptor, context):
    session = await get_session_registry().get(context['run_id'])
    if not session or session['runner_id'] != descriptor.id or session.get('execution_query') is None:
        raise RunnerExecutionError(descriptor.id, 'No matching active runtime session')
    execution = get_query_execution_context(session['execution_query'])
    start = _start(descriptor, context, session)
    deadline = (context.get('runtime') or {}).get('hard_deadline_at')
    timeout = deadline - time.time() if deadline is not None else 3600
    gateway = gateway_for(ap)
    stream = gateway.run(execution, descriptor.plugin_name, start, timeout=timeout)
    async with contextlib.aclosing(stream):
        async for event in stream:
            # Only the Host can attach queued run outputs. A peer may also
            # finish with just deltas or no text at all for a file-only reply.
            if session.get('runtime_reply_files'):
                if event['type'] == 'message.completed':
                    event['data']['file_ids'] = session.pop('runtime_reply_files')
                elif event['type'] == 'run.completed':
                    message = event['data'].pop('message', {'role': 'assistant', 'content': ''})
                    yield {
                        'type': 'message.completed',
                        'run_id': session['run_id'],
                        'data': {'message': message, 'file_ids': session.pop('runtime_reply_files')},
                    }
            yield event
