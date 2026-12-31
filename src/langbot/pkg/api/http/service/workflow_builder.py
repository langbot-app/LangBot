"""Build and change workflows from drafts, the way the assistant writes them.

A draft lists steps to add or change, steps to remove and, when they change, the
connections. Agents inside steps are written as instructions and tools; the
configuration of their runner is filled in here.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timezone

from ....workflow import access, guide
from ....workflow.flow import blocking_issue, execute_flow
from ....workflow.graph import CATALOG
from ....workflow.memory import RunMemory
from ....workflow.runtime import WorkflowRuntime
from ....workflow.triggers import derive_triggers, start_error, upgrade_graph
from ...application.workflow_catalog import step_operations
from ...application.workflow_operations import bind
from ...graph_secrets import redact_graph
from ..context import ExecutionContext
from .workflow import keep_secrets

LANGBOT_MODELS = 'space-chat-completions'
LOCAL_AGENT = 'plugin:langbot-team/LocalAgent/default'
AGENT_KEYS = ('instructions', 'model_uuid', 'tools', 'knowledge_bases')
MODEL_STEPS = ('llm', 'classify', 'extract')
# Run for real in a dry run: they only compute, or answer inside it.
COMPUTED = {'start', 'condition', 'set', 'transform', 'random', 'remember', 'history', 'reply', 'platform'}
MAX_TESTS = 6
MAX_GRAPH_CHARS = 12_000
NODE_ID = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63}')


class DraftError(ValueError):
    pass


# Agents inside steps


def _prompt_text(value) -> str:
    first = value[0] if isinstance(value, list) and value and isinstance(value[0], dict) else {}
    return str(first.get('content') or '')


def _selector(schema, *kinds):
    return next((item for item in schema if item.get('type') in kinds), None)


async def _runner_schema(ap, context, runner_id) -> list[dict]:
    try:
        return (await ap.runner_registry.get(context, runner_id)).config_schema or []
    except Exception:
        return []


async def default_agent(ap, context) -> dict:
    try:
        runners = await ap.runner_registry.list_runners(context, bound_plugins=None)
    except Exception:
        runners = []
    runner = next((item for item in runners if item.id == LOCAL_AGENT), runners[0] if runners else None)
    if runner is None:
        raise DraftError('No Agent runner is installed. Install langbot-team/LocalAgent first.')
    values = ap.pipeline_service._get_default_values_from_schema(runner.config_schema)
    if 'remove-think' in values:
        # Answers are read by people and by later steps.
        values['remove-think'] = True
    return {
        'runner': {'id': runner.id},
        'runner_config': {runner.id: values},
        # Tools are added on purpose, one by one.
        'allowed_tools': [],
        'allowed_platform_tools': [],
    }


def callable_model(model) -> bool:
    """LangBot Models are listed before an account is connected, but cannot be called."""
    provider = model.get('provider') or {}
    return provider.get('requester') != LANGBOT_MODELS or any(provider.get('api_keys') or [])


async def default_model(ap, context) -> str | None:
    """The model of the Workspace, else the first one that can be called."""
    models = [model for model in await ap.llm_model_service.get_llm_models(context) if callable_model(model)]
    chosen = await ap.llm_model_service.get_default_model(context)
    if chosen and any(model.get('uuid') == chosen for model in models):
        return chosen
    capable = [model for model in models if 'func_call' in (model.get('abilities') or [])]
    return (capable or models or [{}])[0].get('uuid')


async def _expand_agent(ap, context, config, stored, model_uuid) -> dict:
    """Turn the short form of an Agent into the configuration of its runner."""
    short = {key: config.pop(key) for key in AGENT_KEYS if key in config}
    agent = config.get('agent') if isinstance(config.get('agent'), dict) else None
    agent = copy.deepcopy(agent if agent and 'runner_config' in agent else (stored or {}).get('agent'))
    if not isinstance(agent, dict) or not (agent.get('runner') or {}).get('id'):
        agent = await default_agent(ap, context)
    runner_id = agent['runner']['id']
    schema = await _runner_schema(ap, context, runner_id)
    values = agent.setdefault('runner_config', {}).setdefault(runner_id, {})
    prompt = _selector(schema, 'prompt-editor')
    if 'instructions' in short:
        if prompt is None:
            raise DraftError('This Agent runner has no instructions; use another one')
        rest = values.get(prompt['name'])
        values[prompt['name']] = [
            {'role': 'system', 'content': str(short['instructions'])},
            *(rest[1:] if isinstance(rest, list) else []),
        ]
    selector = _selector(schema, 'model-fallback-selector', 'llm-model-selector', 'select-llm-model')
    if selector is not None:
        name, fallback = selector['name'], selector['type'] == 'model-fallback-selector'
        current = values.get(name)
        current = current.get('primary') if fallback and isinstance(current, dict) else current
        chosen = short.get('model_uuid') or current or model_uuid
        if chosen:
            values[name] = (
                {**(values.get(name) if isinstance(values.get(name), dict) else {}), 'primary': chosen}
                if fallback
                else chosen
            )
            if fallback:
                values[name].setdefault('fallbacks', [])
    if 'knowledge_bases' in short:
        field = _selector(schema, 'knowledge-base-multi-selector', 'select-knowledge-bases')
        if field is None:
            raise DraftError('This Agent runner cannot use knowledge bases')
        values[field['name']] = list(short['knowledge_bases'] or [])
    if 'tools' in short:
        agent['allowed_tools'] = [str(name) for name in short['tools'] or []]
    config['agent'] = agent
    return config


async def _compact_agent(ap, context, config) -> dict:
    agent = config.get('agent') if isinstance(config.get('agent'), dict) else {}
    runner_id = (agent.get('runner') or {}).get('id') or ''
    values = (agent.get('runner_config') or {}).get(runner_id) or {}
    schema = await _runner_schema(ap, context, runner_id) if runner_id else []
    result = {key: value for key, value in config.items() if key != 'agent'}
    if prompt := _selector(schema, 'prompt-editor'):
        result['instructions'] = _prompt_text(values.get(prompt['name']))
    if selector := _selector(schema, 'model-fallback-selector', 'llm-model-selector', 'select-llm-model'):
        model = values.get(selector['name'])
        result['model_uuid'] = model.get('primary') if isinstance(model, dict) else model
    if field := _selector(schema, 'knowledge-base-multi-selector', 'select-knowledge-bases'):
        result['knowledge_bases'] = values.get(field['name']) or []
    result['tools'] = agent.get('allowed_tools') or []
    result['runner'] = runner_id
    return result


# Drafts


def _check_shape(draft):
    for node in draft.get('nodes') or []:
        if not isinstance(node, dict) or not isinstance(node.get('id'), str) or not NODE_ID.fullmatch(node['id']):
            raise DraftError('Every node needs an id of letters, digits and underscores')
        if node.get('type') not in CATALOG:
            raise DraftError(f'{node["id"]}: unknown step type {node.get("type")!r}')
        if not isinstance(node.get('config'), dict):
            raise DraftError(f'{node["id"]}: config must be an object')
    ids = [node['id'] for node in draft.get('nodes') or []]
    if len(ids) != len(set(ids)):
        raise DraftError('Two nodes share an id')
    for edge in draft.get('edges') or []:
        if not isinstance(edge, dict) or not isinstance(edge.get('from'), str) or not isinstance(edge.get('to'), str):
            raise DraftError('Every edge needs from and to')


async def merge(ap, context, draft, stored=None) -> dict:
    """The graph a draft results in."""
    _check_shape(draft)
    base = copy.deepcopy((stored or {}).get('graph') or {'nodes': [], 'edges': []})
    before = {node['id']: node for node in base['nodes']}
    removed = set(draft.get('remove') or [])
    missing = removed - before.keys()
    if missing:
        raise DraftError(f'These steps do not exist: {", ".join(sorted(missing))}')
    model = None
    changed = {}
    for item in draft.get('nodes') or []:
        node = {**copy.deepcopy(item), 'name': str(item.get('name') or before.get(item['id'], {}).get('name') or '')}
        config = node['config']
        old = before.get(node['id']) or {}
        if node['type'] == 'llm':
            config.setdefault('remove_think', (old.get('config') or {}).get('remove_think', True))
        if node['type'] in MODEL_STEPS or node['type'] == 'agent':
            model = model or await default_model(ap, context)
        if node['type'] == 'agent':
            config.pop('runner', None)
            node['config'] = await _expand_agent(ap, context, config, old.get('config'), model)
        elif node['type'] in MODEL_STEPS and not config.get('model_uuid'):
            config['model_uuid'] = (old.get('config') or {}).get('model_uuid') or model or ''
        elif node['type'] == 'ask' and config.get('mode') == 'form':
            config.setdefault('options', [{'id': 'submitted', 'label': 'OK'}])
        elif node['type'] == 'start' and config.get('type') == 'webhook' and 'secret' not in config:
            secret = (old.get('config') or {}).get('secret')
            if secret:
                config['secret'] = secret
        if old.get('position') and 'position' not in node:
            node['position'] = old['position']
        changed[node['id']] = node
    edges = draft.get('edges')
    if len(base['nodes']) == 1 and not base['edges'] and any(node['type'] == 'start' for node in changed.values()):
        # The start every new workflow has gives way to the ones it is built with.
        only = base['nodes'][0]['id']
        if only not in changed and not any(edge['from'] == only for edge in edges or []):
            removed.add(only)
    nodes = [changed.pop(node['id'], node) for node in base['nodes'] if node['id'] not in removed]
    nodes.extend(changed.values())
    kept = {node['id'] for node in nodes}
    edges = base['edges'] if edges is None else copy.deepcopy(edges)
    graph = {
        'nodes': nodes,
        'edges': [edge for edge in edges if draft.get('edges') is not None or {edge['from'], edge['to']} <= kept],
    }
    settings = draft.get('settings')
    settings = base.get('settings') if settings is None else copy.deepcopy(settings)
    if settings:
        graph['settings'] = settings
    if 'share_sandbox' in draft or 'share_sandbox' in base:
        graph['share_sandbox'] = draft.get('share_sandbox', base.get('share_sandbox'))
    return keep_secrets(graph, (stored or {}).get('graph') or {'nodes': []})


EXPLAINED = {
    'ref_not_upstream': 'refers to a step that does not run before it',
    'ref_unknown_key': 'refers to an output that does not exist',
    'branch_unknown': 'an edge uses a branch this step does not have',
    'invalid_graph': 'two edges leave the same slot, or an edge points to a missing step or a start',
    'event_action_mismatch': 'the event of this flow does not offer this action',
    'required_missing': 'a required field is missing',
    'model_not_found': 'the model does not exist',
    'target_not_found': 'the target does not exist',
    'duplicate_start': 'another start listens to the same thing',
    'operation_not_found': 'this operation is not available',
    'unreachable': 'no start leads here',
    'ref_maybe_empty': 'may be empty, because some path skips the step it reads',
}


def _explain(graph, issues):
    nodes = {node['id']: node for node in graph['nodes']}
    rows = []
    for issue in issues:
        row = {key: issue[key] for key in ('severity', 'node_id', 'field', 'code') if issue.get(key)}
        if issue['code'] == 'trigger_invalid' and issue.get('node_id') in nodes:
            row['message'] = start_error(nodes[issue['node_id']]['config'])
        elif issue['code'] in EXPLAINED:
            row['message'] = EXPLAINED[issue['code']]
        rows.append(row)
    return rows[:40]


async def _resource_issues(ap, context, graph):
    """What validation of a graph does not look up: tools, knowledge bases, bots and Agent models."""
    issues = []
    nodes = graph['nodes']

    def add(node, field, message):
        issues.append({'severity': 'error', 'node_id': node['id'], 'field': field, 'message': message})

    kinds = {node['type'] for node in nodes}
    usable = set()
    if kinds & {'agent', *MODEL_STEPS}:
        usable = {
            model['uuid'] for model in await ap.llm_model_service.get_llm_models(context) if callable_model(model)
        }

    def check_model(node, uuid):
        if not uuid:
            add(node, 'model_uuid', 'No model is configured in this Workspace')
        elif '{{' not in str(uuid) and uuid not in usable:
            add(node, 'model_uuid', f'The model {uuid} does not exist or cannot be called; leave model_uuid out')

    if kinds & {'tool', 'agent'}:
        names = {
            item.get('name') for item in await ap.tool_mgr.get_tool_catalog(ExecutionContext.from_request(context))
        }
    bots = None
    for node in nodes:
        config = node['config']
        if node['type'] == 'tool' and config.get('tool') and config['tool'] not in names:
            add(node, 'tool', f'The tool {config["tool"]} is not available; look it up with topic "tools"')
        if node['type'] == 'agent':
            for name in (config.get('agent') or {}).get('allowed_tools') or []:
                if name not in names:
                    add(node, 'tools', f'The tool {name} is not available; look it up with topic "tools"')
            compact = await _compact_agent(ap, context, config)
            if 'model_uuid' in compact:
                check_model(node, compact['model_uuid'])
            knowledge = compact.get('knowledge_bases') or []
        else:
            knowledge = [config['kb_uuid']] if node['type'] == 'knowledge' and config.get('kb_uuid') else []
        for uuid in knowledge:
            if '{{' not in str(uuid) and await ap.knowledge_service.get_knowledge_base(context, uuid) is None:
                add(node, 'knowledge_bases', f'The knowledge base {uuid} does not exist')
        if node['type'] in MODEL_STEPS:
            check_model(node, config.get('model_uuid'))
        bot = config.get('bot_uuid')
        if isinstance(bot, str) and bot and '{{' not in bot:
            if bots is None:
                bots = {item['uuid'] for item in await ap.bot_service.get_bots(context)}
            if bot not in bots:
                add(node, 'bot_uuid', f'The bot {bot} does not exist')
    return issues


async def check(ap, context, draft, stored=None) -> tuple[dict, list[dict]]:
    """The resulting graph and everything wrong with it, errors first."""
    graph = upgrade_graph(await merge(ap, context, draft, stored))
    if not any(node['type'] == 'start' for node in graph['nodes']):
        raise DraftError('Add a start step that says when the workflow runs')
    ap.workflow_service.check_masked(graph)
    issues = await ap.workflow_service.validate_graph(context, graph)
    issues = [*_explain(graph, issues), *await _resource_issues(ap, context, graph)]
    ap.workflow_service.check_grants(context, (stored or {}).get('graph'), graph)
    return graph, sorted(issues, key=lambda item: item['severity'] != 'error')


def errors(issues):
    return [item for item in issues if item['severity'] == 'error']


# Dry runs


def _sample_fields(fields):
    sample = {'number': 1, 'boolean': True, 'list': ['sample']}
    result = {}
    for field in fields or []:
        if isinstance(field, dict) and field.get('key'):
            options = field.get('options')
            options = options if isinstance(options, list) else str(options or '').replace('，', ',').split(',')
            first = str(options[0]).strip() if options and str(options[0]).strip() else 'sample'
            result[field['key']] = sample.get(field.get('type'), first)
    return result


def _sample(samples, replies):
    """Stand in for every step that would reach a model, a person or the outside."""

    def stand_in(node, inputs):
        kind, config = node['type'], inputs
        if kind in COMPUTED:
            return None
        given = samples.get(node['id'])
        given = given if isinstance(given, dict) else {}
        branch = None
        if kind == 'call' and config.get('deliver') == 'dispatch':
            outputs = {'request_id': 'preview-' + node['id'], 'run_id': '', 'status': 'simulated'}
        elif kind == 'agent_receipt':
            outputs = {'run_id': '', 'status': 'simulated', 'output_artifact_ids': []}
        elif kind in ('agent', 'call', 'llm'):
            outputs = {'text': f'({node["name"] or kind})', **_sample_fields(config.get('fields'))}
            if config.get('fields'):
                outputs['ok'] = True
        elif kind == 'extract':
            outputs = {**_sample_fields(config.get('fields')), 'ok': True}
        elif kind == 'classify':
            row = next((r for r in config['categories'] if r['id'] == given.get('branch')), config['categories'][0])
            outputs = {'category': row['label']}
            branch = row['id']
        elif kind == 'ask':
            rows = config.get('options') or []
            row = next((r for r in rows if r['id'] == given.get('branch')), rows[0] if rows else {'id': 'else'})
            outputs = {'answer': row.get('label', ''), 'answered': True, **_sample_fields(config.get('fields'))}
            branch = row['id']
            replies.append(str(config.get('text') or ''))
        elif kind == 'http':
            outputs = {'status': 200, 'body': '', 'json': None}
        elif kind == 'knowledge':
            outputs = {'text': '(knowledge)', 'chunks': []}
        elif kind == 'code':
            outputs = {key: '' for key in config.get('outputs') or []}
        elif kind == 'send':
            replies.append(f'[{config.get("target_type")} {config.get("target_id")}] {config.get("text") or ""}')
            outputs = {'sent': True}
        else:
            outputs = {key: None for key in CATALOG[kind]['outputs'] if key != 'error'}
        if kind in ('agent', 'call') and config.get('deliver', 'reply' if kind == 'call' else 'collect') == 'reply':
            replies.append(outputs['text'])
        if given.get('branch') == 'else' and CATALOG[kind]['branches'] != 'none':
            branch = 'else'
            outputs = {**outputs, **({'category': 'else'} if kind == 'classify' else {'answer': '', 'answered': False})}
        outputs.update({key: value for key, value in given.items() if key != 'branch'})
        return outputs, branch

    return stand_in


def _brief(value, limit=200):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return value if len(text) <= limit else text[:limit] + '…'


async def dry_run(ap, context, graph, issues, test) -> dict:
    """Walk one path without touching anything: models, people and the outside are stood in for."""
    from .workflow_run import _mock_session, _test_event, plain_text

    execution = ExecutionContext.from_request(context)
    text = str(test.get('text') or '')
    group = test.get('session_type') == 'group'
    triggers = derive_triggers(graph)
    start = test.get('start')
    trigger = (
        next((item for item in triggers if item['start'] == start), None)
        if start
        else (triggers[0] if triggers else None)
    )
    if trigger is None:
        return {'start': start, 'ok': False, 'error': 'This start cannot run'}
    kind = trigger['type']
    message = {
        key: '' for key in ('sender_id', 'sender_name', 'chat_id', 'message_id', 'platform', 'bot_uuid', 'event_type')
    }
    message.update(
        text=text or ('hello' if kind == 'message' else ''),
        sender_id='user',
        sender_name='User',
        platform='manual',
        chat_id='chat',
        chat_type='group' if group else 'private',
        is_group=group,
        group_id='chat' if group else None,
        trigger=kind,
        images=[],
        voice=None,
        args=test.get('args') or {},
        payload=test.get('payload') or {},
        event={},
        target={},
    )
    session = {
        'event_type': 'message.received',
        'data': {'text': message['text']},
        'actor': {'actor_type': 'user', 'actor_id': 'user', 'actor_name': 'User'},
        'delivery': {'reply_target': {'target_type': 'group' if group else 'person', 'target_id': 'chat'}},
    }
    if kind == 'event':
        event_type = next((item for item in trigger['events'] if '*' not in item), 'group.member_joined')
        data, entered, session = _test_event({'type': event_type, 'data': test.get('event') or {}}, text, 'chat')
        message.update(
            event=data,
            event_type=event_type,
            sender_id=entered.sender_id or 'user',
            sender_name=entered.sender_name or 'User',
            is_group=entered.is_group,
            group_id=entered.group_id,
        )
    elif kind in ('schedule', 'webhook'):
        target = (trigger.get('targets') or [{}])[0]
        message.update(target=target, chat_id=target.get('id', 'chat'))
        session = {'delivery': {'reply_target': {'target_type': target.get('type'), 'target_id': target.get('id')}}}
    runtime = WorkflowRuntime(execution, test=True, simulate=True, test_history=[], session_id='dry-run')
    # Simulated whatever started it, so nothing here can reach a bot.
    runtime.platform_session = _mock_session(session)
    memory = RunMemory(
        None,
        execution.workspace_uuid,
        'draft',
        'manual',
        message['sender_id'],
        message['group_id'],
        test=True,
        session_id='dry-run',
        initial=test.get('memory') if isinstance(test.get('memory'), dict) else None,
    )
    runtime.state = memory
    bind(ap, runtime)
    said: list[str] = []

    async def reply(chain, quote):
        said.append(plain_text(chain))

    runtime.reply_sender = reply
    steps, error = await execute_flow(
        graph,
        message,
        ap=ap,
        runtime=runtime,
        memory=memory.values,
        save_memory=memory.write,
        history=[],
        models=None,
        targets=None,
        issues=issues,
        start=trigger['start'],
        now=datetime.now(timezone.utc),
        sample=_sample(test.get('samples') if isinstance(test.get('samples'), dict) else {}, said),
    )
    return {
        'start': trigger['start'],
        'ok': error is None,
        **({'error': error} if error else {}),
        'path': [f'{item["node_id"]}:{item["branch"]}' if item['branch'] else item['node_id'] for item in steps],
        'replies': [_brief(item) for item in said],
        'outputs': {
            item['node_id']: {key: _brief(value) for key, value in item['outputs'].items()}
            for item in steps
            if item['node_type'] not in ('start', 'reply', 'send') and item['outputs']
        },
    }


async def dry_runs(ap, context, graph, issues, tests) -> list[dict]:
    if blocking_issue(graph, [item for item in issues if 'code' in item]):
        return []
    tests = [item for item in tests or [] if isinstance(item, dict)][:MAX_TESTS]
    covered = {item.get('start') for item in tests}
    starts = [item['start'] for item in derive_triggers(graph)]
    if not tests or None not in covered:
        tests = [*tests, *({'start': ident} for ident in starts if ident not in covered)][:MAX_TESTS]
    results = []
    for test in tests:
        try:
            results.append(await dry_run(ap, context, graph, [item for item in issues if 'code' in item], test))
        except Exception as exc:
            results.append({'start': test.get('start'), 'ok': False, 'error': str(exc) or type(exc).__name__})
    return results


# Preview for whoever confirms


def preview(graph, stored=None) -> dict:
    """Steps in reading order, and what happens to each."""
    before = {node['id']: node for node in ((stored or {}).get('graph') or {}).get('nodes') or []}
    after = {node['id']: node for node in graph['nodes']}
    following: dict[str, list[tuple[str | None, str]]] = {}
    for edge in graph['edges']:
        following.setdefault(edge['from'], []).append((edge.get('branch'), edge['to']))
    rows, seen = [], set()

    def label(node, branch):
        if branch in (None, 'else'):
            return branch
        rows_of = node['config'].get(CATALOG[node['type']]['branches'])
        row = next((r for r in rows_of or [] if isinstance(r, dict) and r.get('id') == branch), {})
        return row.get('label') or branch

    def walk(ident, depth, branch):
        if ident in seen or ident not in after:
            return
        seen.add(ident)
        node, old = after[ident], before.get(ident)
        change = 'added' if old is None else 'kept'
        if old is not None and (old['config'], old.get('name') or '') != (node['config'], node.get('name') or ''):
            change = 'changed'
        rows.append(
            {
                'id': ident,
                'type': node['type'],
                'name': node.get('name') or '',
                'trigger': node['config'].get('type') if node['type'] == 'start' else None,
                'events': node['config'].get('events') or [] if node['type'] == 'start' else [],
                'action': _action_label(node) if node['type'] == 'platform' else None,
                'detail': _detail(node),
                'depth': min(depth, 6),
                'branch': branch,
                'change': change if stored else 'added',
            }
        )
        next_steps = following.get(ident) or []
        for via, target in next_steps:
            walk(target, depth + (1 if len(next_steps) > 1 or via else 0), label(node, via))

    for node in graph['nodes']:
        if node['type'] == 'start':
            walk(node['id'], 0, None)
    for ident in after:
        walk(ident, 0, None)
    removed = [
        {'id': ident, 'type': node['type'], 'name': node.get('name') or '', 'change': 'removed', 'depth': 0}
        for ident, node in before.items()
        if ident not in after
    ]
    return {'steps': [*rows, *removed][:200], 'operations': sorted(access.workspace_operations(graph))}


def _action_label(node):
    from ....agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME

    name = node['config'].get('action')
    known = PLATFORM_TOOLS_BY_NAME.get(name)
    return known.label if known else {'en_US': str(name or '')}


def _detail(node) -> str:
    """The one thing about a step worth reading before agreeing to it."""
    config = redact_graph({'nodes': [node], 'edges': []})['nodes'][0]['config']
    kind = node['type']
    agent = config.get('agent') if isinstance(config.get('agent'), dict) else {}
    values = (agent.get('runner_config') or {}).get((agent.get('runner') or {}).get('id')) or {}
    prompt = next((_prompt_text(item) for item in values.values() if _prompt_text(item)), '')
    tools = ', '.join(agent.get('allowed_tools') or [])
    params = json.dumps(config['params'], ensure_ascii=False) if config.get('params') else ''
    text = {
        'start': str(
            config.get('name') or config.get('cron') or (config.get('every') and f'{config["every"]} min') or ''
        ),
        'agent': ' · '.join(part for part in (prompt, tools) if part),
        'http': f'{config.get("method") or "GET"} {config.get("url") or ""}',
        'tool': f'{config.get("tool")} {params}'.strip(),
        'operation': f'{config.get("operation")} {params}'.strip(),
        'platform': params,
        'send': f'{config.get("target_type")} {config.get("target_id")}: {config.get("text") or ""}',
        'call': f'{config.get("target_type")} {config.get("target_uuid")}',
        'agent_receipt': config.get('action', 'query'),
        'code': str(config.get('code') or ''),
        'llm': str(config.get('prompt') or ''),
        'knowledge': str(config.get('query') or ''),
    }.get(kind)
    if text is None:
        text = str(config.get('text') or config.get('input') or '')
    return text[:600]


# What the assistant reads


async def compact_graph(ap, context, workflow, only=None) -> dict:
    """A saved workflow in the form drafts are written in."""
    graph = redact_graph(workflow['graph'])
    nodes = []
    for node in graph['nodes']:
        config = node['config']
        if node['type'] == 'agent':
            config = await _compact_agent(ap, context, config)
        nodes.append({'id': node['id'], 'type': node['type'], 'name': node.get('name') or '', 'config': config})
    result = {
        'uuid': workflow['uuid'],
        'name': workflow['name'],
        'description': workflow.get('description') or '',
        'nodes': [node for node in nodes if not only or node['id'] in only],
        'edges': graph['edges'],
        'settings': graph.get('settings') or [],
    }
    if 'share_sandbox' in graph:
        result['share_sandbox'] = graph['share_sandbox']
    if not only and len(json.dumps(result, ensure_ascii=False)) > MAX_GRAPH_CHARS:
        result['nodes'] = [{key: node[key] for key in ('id', 'type', 'name')} for node in nodes]
        result['note'] = 'Too large to show at once. Read the configs you need with "steps".'
    return result


async def topic(ap, context, name, query=None) -> object:
    """Look something up for a draft."""
    needle = (query or '').strip().lower()

    def wanted(*texts):
        return not needle or any(needle in str(text).lower() for text in texts)

    if name in guide.STEPS:
        return guide.step_guide(name)
    if name == 'events':
        from ....agent.runner.platform_tools import PLATFORM_TOOL_DEFINITIONS, _event_matches

        own = {'event_reply': 'step reply', 'request_interaction': 'step ask'}
        return {
            event: {
                'fields': fields,
                'actions': [
                    own.get(tool.name, tool.name)
                    for tool in PLATFORM_TOOL_DEFINITIONS
                    if tool.scope == 'event' and _event_matches(event, tool.event_patterns)
                ],
            }
            for event, fields in guide.EVENTS.items()
            if wanted(event, fields)
        }
    if name == 'platform_actions':
        from ....agent.runner.platform_tools import platform_tool_catalog
        from ....workflow.operations import STEP_ONLY_TOOLS

        return [
            {
                'action': tool['name'],
                'description': tool['description'].get('en_US'),
                'params': tool['parameters'].get('properties') or {},
                'required': tool['parameters'].get('required') or [],
            }
            for tool in platform_tool_catalog()
            if tool['name'] not in STEP_ONLY_TOOLS and wanted(tool['name'], tool['description'].get('en_US'))
        ][:30]
    if name == 'tools':
        catalog = await ap.tool_mgr.get_tool_catalog(ExecutionContext.from_request(context))
        rows = [item for item in catalog if wanted(item.get('name'), item.get('description'), item.get('human_desc'))]
        return [
            {
                'tool': item['name'],
                'source': item.get('source'),
                'source_id': item.get('source_id'),
                'description': str(item.get('human_desc') or item.get('description') or '')[:200],
                **({'params': item.get('parameters')} if len(rows) <= 5 else {}),
            }
            for item in rows[:40]
        ]
    if name == 'operations':
        rows = [
            item
            for item in step_operations(ap, context)
            if item['grantable'] and wanted(item['id'], item['summary'], *item['label'].values())
        ]
        return [
            {
                'operation': item['id'],
                'summary': item['summary'],
                'changes': item['side_effect'],
                **({'params': item['input_schema'].get('properties') or {}} if len(rows) <= 5 else {}),
            }
            for item in rows[:40]
        ]
    return {
        'error': f'Unknown topic. Use one of: {", ".join([*guide.STEPS, "events", "tools", "operations", "platform_actions"])}'
    }
