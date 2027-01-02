"""Workflow step catalog, template substitution and draft validation.

A graph holds one ``start`` step per trigger. Each start leads into its own
flow; flows and branches may share later steps, but never form a cycle.
"""

import re
from collections import defaultdict
from fnmatch import fnmatchcase

import regex
from jinja2 import TemplateError

from .delegation_config import DelegationConfigError, parse_dispatch, parse_receipt
from .templates import references, render as render
from .triggers import start_conflicts, start_error
from .values import is_empty, number, yes_no


RESERVED = {'memory', 'now', 'trigger', 'settings', '_render_budget', '_words', '_json'}
# The levels of modelmgr.reasoning; which of them a model has is checked when it is called.
REASONING_LEVELS = ('provider_default', 'disabled', 'enabled', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
RUN_VALUE = re.compile(r'\bmemory\.run\.(\w+)')


def _step(category, outputs='', config='', branches='none', terminal=False):
    return dict(
        category=category, outputs=outputs.split(), config_keys=config.split(), branches=branches, terminal=terminal
    )


CATALOG = {
    'start': _step(
        'logic',
        'trigger text sender_id sender_name is_group group_id chat_type chat_id message_id platform bot_uuid images voice args event event_type payload target',
    ),
    'agent': _step('ai', 'text', 'agent input deliver use_history fields on_error retry'),
    'tool': _step('action', 'text result', 'tool source source_id params on_error retry'),
    'operation': _step('action', 'text result', 'operation params on_error'),
    'call': _step('ai', 'text', 'target_type target_uuid text deliver on_error'),
    'dispatch_agent': _step(
        'ai',
        'request_id run_id status',
        'target_uuid bot_uuid allowed_chats allowed_senders text input_files ttl_seconds',
    ),
    'agent_receipt': _step(
        'ai', 'request_id run_id status output_artifact_ids delivery message_id', 'dispatch_id action reply_files'
    ),
    'llm': _step(
        'ai',
        'text error',
        'model_uuid reasoning prompt use_history use_images remove_think temperature max_tokens on_error',
    ),
    'classify': _step('ai', 'category', 'model_uuid reasoning input instruction categories', 'categories'),
    'extract': _step('ai', 'ok', 'model_uuid reasoning input instruction fields'),
    'knowledge': _step('ai', 'text chunks', 'kb_uuid query top_k'),
    'random': _step('logic', 'value', 'mode items weights min max seed'),
    'code': _step('logic', '', 'language code inputs outputs'),
    'history': _step('logic', 'messages text count', 'scope limit since_hours'),
    'tts': _step('ai', 'voice', 'model_uuid text voice'),
    'convert': _step('action', 'image images width height text code reason', 'mode input template width data'),
    'asr': _step('ai', 'text', 'model_uuid voice'),
    'platform': _step('action', 'result error', 'bot_uuid action params on_error'),
    'condition': _step('logic', 'matched error', 'cases', 'cases'),
    'remember': _step('logic', 'value', 'scope items expires'),
    'set': _step('logic', '', 'items'),
    'transform': _step(
        'logic', 'value', 'mode input rows fallback find with separator position digits op by format kind pattern all'
    ),
    'reply': _step('action', 'sent', 'content quote'),
    'ask': _step('action', 'answer answered', 'text mode options fields timeout responders', 'options'),
    'send': _step('action', 'sent', 'bot_uuid target_type target_id content'),
    'http': _step('action', 'status body json error', 'method url headers body timeout on_error'),
    'handoff': _step('action', config='target_type target_uuid text', terminal=True),
    # `each` runs once per item; when that path ends the next item starts, then `else` follows.
    'loop': _step('logic', 'item index count items results', 'items limit', 'loop'),
    'delay': _step('logic', 'waited', 'amount unit'),
    'table': _step(
        'action', 'rows row count id', 'table action values filters row_id order_by descending limit on_error'
    ),
}
LOOP_BRANCHES = ('each', 'else')
DELAY_UNITS = {'seconds': 1, 'minutes': 60, 'hours': 3600}
MAX_DELAY_SECONDS = 24 * 3600
TABLE_ACTIONS = ('insert', 'find', 'update', 'delete', 'count')


def _strings(value, path='config'):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, (list, dict)):
        for key, item in enumerate(value) if isinstance(value, list) else value.items():
            yield from _strings(item, f'{path}.{key}')


SETTING_TYPES = ('text', 'number', 'boolean', 'choice', 'list', 'secret')


def settings_value(item):
    """A workflow setting as its steps read it."""
    kind, value = item.get('type', 'text'), item.get('value')
    if kind == 'number':
        return number(value)
    if kind == 'boolean':
        return yes_no(value)
    if kind == 'list':
        items = value if isinstance(value, list) else str(value or '').splitlines()
        return [str(part).strip() for part in items if str(part).strip()]
    return '' if value is None else str(value)


def reachable(graph, sources):
    """Step ids a run starting at ``sources`` can visit, including the sources."""
    following = defaultdict(list)
    for edge in graph['edges']:
        following[edge['from']].append(edge['to'])
    seen, queue = set(), list(sources)
    while queue:
        ident = queue.pop()
        if ident not in seen:
            seen.add(ident)
            queue.extend(following[ident])
    return seen


def event_action_patterns(node):
    """Events whose own API includes the action of a platform step."""
    from ..agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME

    definition = PLATFORM_TOOLS_BY_NAME.get(node['config'].get('action'))
    return definition.event_patterns if definition is not None and definition.scope == 'event' else None


def start_events(start):
    config = start['config']
    kind = config.get('type', 'message')
    if kind in ('message', 'command'):
        return ['message.received']
    events = config.get('events') if kind == 'event' else None
    return [event for event in events if isinstance(event, str)] if isinstance(events, list) else []


def validate(graph, *, models=None, targets=None):
    """Validate a draft; resource catalogs, when supplied, must be workspace scoped."""
    issues = []

    def issue(code, node=None, field=None, severity='error'):
        entry = {'code': code, 'severity': severity}
        if node:
            entry['node_id'] = node
        if field:
            entry['field'] = field
        if entry not in issues:
            issues.append(entry)

    if not isinstance(graph, dict) or not all(isinstance(graph.get(key), list) for key in ('nodes', 'edges')):
        issue('invalid_graph')
        return issues
    if 'share_sandbox' in graph and type(graph['share_sandbox']) is not bool:
        issue('invalid_graph', field='share_sandbox')
    nodes = {}
    outputs = {}
    branches = {}
    starts = []
    for node in graph['nodes']:
        if not isinstance(node, dict) or not isinstance(node.get('id'), str) or not node['id']:
            issue('required_missing', field='id')
            continue
        ident = node['id']
        kind = node.get('type')
        if ident in nodes or ident in RESERVED:
            issue('invalid_graph', ident)
            continue
        if not isinstance(kind, str) or kind not in CATALOG or not isinstance(node.get('config'), dict):
            issue('required_missing', ident, 'type' if not isinstance(kind, str) or kind not in CATALOG else 'config')
            continue
        nodes[ident] = node
        config = node['config']
        outputs[ident] = set(CATALOG[kind]['outputs'])
        if kind == 'code':
            declared = config.get('outputs', [])
            if not isinstance(declared, list) or not all(isinstance(key, str) and key for key in declared):
                issue('required_missing', ident, 'outputs')
            else:
                outputs[ident].update(declared)
            if config.get('language', 'python') != 'python':
                issue('unsupported_type', ident, 'language')
        if kind == 'start':
            starts.append(ident)
            if start_error(config):
                issue('trigger_invalid', ident)
        required = {
            'llm': ('model_uuid', 'prompt'),
            'agent': ('agent',),
            'tool': ('tool',),
            'operation': ('operation',),
            'call': ('target_type', 'target_uuid'),
            'extract': ('model_uuid', 'fields'),
            'classify': ('model_uuid',),
            'http': ('url',),
            'knowledge': ('kb_uuid', 'query'),
            'code': ('code',),
            'tts': ('model_uuid', 'text'),
            'convert': ('mode', 'input'),
            'asr': ('model_uuid', 'voice'),
            'platform': ('action',),
            'random': ('mode',) if config.get('mode') == 'number' else ('mode', 'items'),
            'reply': () if config.get('text') else ('content',),
            'ask': ('text', 'fields') if config.get('mode') == 'form' else ('text',),
            'send': ('target_type', 'target_id') if config.get('text') else ('target_type', 'target_id', 'content'),
            'handoff': ('target_type', 'target_uuid'),
            'remember': ('items',),
            'set': ('items',),
            'transform': ('mode',) if config.get('mode') == 'date' else ('mode', 'input'),
            'condition': ('cases',),
            'delay': ('amount',),
            'table': ('table', 'action'),
        }
        for key in required.get(kind, ()):
            value = config.get(key)
            # A transform can consume typed literals, including zero and False.
            missing = is_empty(value) if kind == 'transform' and key == 'input' else not value
            if missing:
                issue('required_missing', ident, key)
        if config.get('reasoning') not in (None, '', *REASONING_LEVELS):
            issue('unsupported_type', ident, 'reasoning')
        model = config.get('model_uuid')
        if models is not None and isinstance(model, str) and model and '{{' not in model and model not in models:
            issue('model_not_found', ident, 'model_uuid')
        if kind in ('dispatch_agent', 'agent_receipt'):
            try:
                (parse_dispatch if kind == 'dispatch_agent' else parse_receipt)(config)
            except DelegationConfigError as exc:
                issue(exc.code, ident, exc.field)
        target_type = 'agent' if kind == 'dispatch_agent' else config.get('target_type')
        target = config.get('target_uuid')
        if (
            targets is not None
            and isinstance(target, str)
            and target
            and '{{' not in target
            and (
                not isinstance(target_type, str)
                or (target_type, target) not in targets
                or (kind == 'dispatch_agent' and ('event_processor', target) in targets)
            )
        ):
            issue('target_not_found', ident, 'target_uuid')
        if kind == 'delay':
            amount, unit = number(config.get('amount')), config.get('unit', 'minutes')
            if unit not in DELAY_UNITS:
                issue('unsupported_type', ident, 'unit')
            elif amount is not None and not 0 < amount * DELAY_UNITS[unit] <= MAX_DELAY_SECONDS:
                issue('out_of_range', ident, 'amount')
        if kind == 'loop' and config.get('items') in (None, ''):
            issue('required_missing', ident, 'items')
        if kind == 'table' and config.get('action') and config['action'] not in TABLE_ACTIONS:
            issue('unsupported_type', ident, 'action')
        if kind == 'table' and config.get('action') in ('update', 'delete'):
            if not config.get('row_id') and not config.get('filters'):
                issue('required_missing', ident, 'filters')
        group = CATALOG[kind]['branches']
        if group == 'loop':
            branches[ident] = set(LOOP_BRANCHES)
        elif group != 'none':
            branches[ident] = {'else'}
            rows = config.get(group)
            if not isinstance(rows, list) or not rows:
                issue('empty_category' if kind == 'classify' else 'required_missing', ident, group)
            else:
                for row_index, row in enumerate(rows):
                    key = row.get('id') if isinstance(row, dict) else None
                    if kind == 'condition' and isinstance(row, dict) and isinstance(row.get('rules'), list):
                        for index, rule in enumerate(row['rules']):
                            if not isinstance(rule, dict) or rule.get('op') != 'regex':
                                continue
                            pattern = rule.get('right', '')
                            if isinstance(pattern, str) and any(mark in pattern for mark in ('{{', '{%', '{#')):
                                continue
                            try:
                                regex.compile(pattern)
                            except (TypeError, regex.error):
                                issue('invalid_regex', ident, f'cases.{row_index}.rules.{index}.right')
                    if (
                        not isinstance(key, str)
                        or not key
                        or key in branches[ident]
                        or (kind in ('classify', 'ask') and not row.get('label'))
                    ):
                        issue('empty_category' if kind == 'classify' else 'branch_unknown', ident, group)
                    else:
                        branches[ident].add(key)
        if config.get('on_error') == 'continue':
            outputs[ident].add('error')
        if kind == 'agent' and not (((config.get('agent') or {}).get('runner') or {}).get('id')):
            issue('required_missing', ident, 'agent')
        if kind == 'agent' and config.get('fields'):
            outputs[ident].add('ok')
        if kind in ('extract', 'remember', 'set', 'agent') or (kind == 'ask' and config.get('mode') == 'form'):
            key = 'fields' if kind in ('extract', 'agent', 'ask') else 'items'
            rows = config.get(key)
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and isinstance(row.get('key'), str) and row['key']:
                        outputs[ident].add(row['key'])
                    else:
                        issue('required_missing', ident, key)
    if not starts:
        issue('start_missing')
    for ident in start_conflicts([nodes[ident] for ident in starts]):
        issue('duplicate_start', ident)
    outgoing = defaultdict(dict)
    parents = defaultdict(set)
    valid_edges = []
    for edge in graph['edges']:
        if not isinstance(edge, dict) or not all(
            isinstance(edge.get(key), str) and edge[key] in nodes for key in ('from', 'to')
        ):
            issue('invalid_graph')
            continue
        source, dest, branch = edge['from'], edge['to'], edge.get('branch')
        if nodes[source]['type'] == 'handoff':
            issue('handoff_has_next', source)
        if branch is not None and not isinstance(branch, str):
            issue('branch_unknown', source)
            continue
        if branch not in branches.get(source, {None}):
            issue('branch_unknown', source)
        if branch in outgoing[source] or dest in starts:
            issue('invalid_graph', dest)
            continue
        outgoing[source][branch] = dest
        parents[dest].add(source)
        valid_edges.append({'from': source, 'to': dest})
    edges = {'edges': valid_edges}
    runnable = reachable(edges, starts)
    ancestors = {}
    for ident in nodes:
        seen, queue = set(), list(parents[ident])
        while queue:
            current = queue.pop()
            if current not in seen:
                seen.add(current)
                queue.extend(parents[current])
        ancestors[ident] = seen
        if ident in seen:
            issue('cycle', ident)
        if ident not in runnable:
            issue('unreachable', ident, severity='warning')
    for ident, node in nodes.items():
        if node['type'] == 'dispatch_agent' and not any(
            start in ancestors[ident] and nodes[start]['config'].get('type', 'message') == 'message' for start in starts
        ):
            issue('dispatch_message_only', ident)
        patterns = event_action_patterns(node) if node['type'] == 'platform' else None
        events = [event for start in starts if start in ancestors[ident] for event in start_events(nodes[start])]
        if patterns and not any(fnmatchcase(e, p) or fnmatchcase(p, e) for e in events for p in patterns):
            issue('event_action_mismatch', ident, 'action')
    trigger_outputs = set(CATALOG['start']['outputs'])
    settings = {item.get('key') for item in graph.get('settings') or [] if isinstance(item, dict)}
    for item in graph.get('settings') or []:
        key = item.get('key') if isinstance(item, dict) else None
        if not isinstance(key, str) or not key.isidentifier() or item.get('type', 'text') not in SETTING_TYPES:
            issue('setting_invalid', field='settings')
        elif sum(1 for other in graph['settings'] if isinstance(other, dict) and other.get('key') == key) > 1:
            issue('setting_duplicate', field='settings')
    always = {}

    def may_be_empty(source, ident):
        # Some path reaches the step without running the referenced one.
        if source not in always:
            always[source] = reachable(
                {'edges': [edge for edge in valid_edges if source not in (edge['from'], edge['to'])]},
                [start for start in starts if start != source],
            )
        return ident in always[source]

    # Run values set in different branches share their name: the value is only
    # missing on a path that passes none of the steps setting it.
    setters = defaultdict(set)
    for ident, node in nodes.items():
        rows = node['config'].get('items') if node['type'] in ('set', 'remember') else None
        if node['type'] == 'set' or node['config'].get('scope', 'run') == 'run':
            for row in rows if isinstance(rows, list) else ():
                if isinstance(row, dict) and isinstance(row.get('key'), str):
                    setters[row['key'].split('.')[0]].add(ident)

    def may_be_unset(key, ident):
        return ident in reachable(
            {'edges': [edge for edge in valid_edges if not setters[key] & {edge['from'], edge['to']}]}, starts
        )

    for ident, node in nodes.items():
        if node['type'] == 'start':
            continue
        if node['type'] == 'agent_receipt':
            source = node['config'].get('dispatch_id')
            if (
                isinstance(source, str)
                and source
                and (
                    source not in ancestors[ident]
                    or nodes[source]['type'] != 'dispatch_agent'
                    or may_be_empty(source, ident)
                )
            ):
                issue('invalid_dispatch_source', ident, 'dispatch_id')
        for path, text in _strings(node['config']):
            if (node['type'], path) in {('code', 'config.code'), ('convert', 'config.template')}:
                continue
            if not any(mark in text for mark in ('{{', '{%', '{#')):
                continue
            try:
                names, refs = references(text)
            except TemplateError:
                issue('template_invalid', ident, path)
                continue
            for key in set(RUN_VALUE.findall(text)):
                if key in setters and may_be_unset(key, ident):
                    issue('ref_maybe_empty', ident, path, severity='warning')
            for source in names:
                if source in ('trigger', 'settings'):
                    continue
                if source not in ancestors[ident]:
                    issue('ref_not_upstream', ident, path)
                elif may_be_empty(source, ident):
                    issue('ref_maybe_empty', ident, path, severity='warning')
            for source, key in refs:
                known = (
                    trigger_outputs
                    if source == 'trigger'
                    else settings
                    if source == 'settings'
                    else outputs[source]
                    if source in ancestors[ident]
                    else None
                )
                if known is not None and key not in known:
                    issue('ref_unknown_key', ident, path, severity='warning' if key is None else 'error')
    # A step no start leads to never runs, so its problems never block a run.
    for entry in issues:
        if entry.get('node_id') in nodes and entry['node_id'] not in runnable and entry['code'] != 'cycle':
            entry['severity'] = 'warning'
    return issues
