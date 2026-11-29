"""Workflow step catalog, template substitution and draft validation.

A graph holds one ``start`` step per trigger. Each start leads into its own
flow; flows and branches may share later steps, but never form a cycle.
"""

import re
from collections import defaultdict

import regex
from jinja2 import TemplateError

from .templates import references, render as render
from .triggers import start_conflicts, start_error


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
    'llm': _step('ai', 'text error', 'model_uuid prompt use_history use_images temperature max_tokens on_error'),
    'classify': _step('ai', 'category', 'model_uuid input instruction categories', 'categories'),
    'extract': _step('ai', 'ok', 'model_uuid input fields'),
    'knowledge': _step('ai', 'text chunks', 'kb_uuid query top_k'),
    'random': _step('logic', 'value', 'mode items weights min max seed'),
    'code': _step('logic', '', 'language code inputs outputs'),
    'history': _step('logic', 'messages text', 'scope limit since_hours'),
    'tts': _step('ai', 'voice', 'model_uuid text voice'),
    'asr': _step('ai', 'text', 'model_uuid voice'),
    'platform': _step('action', 'result error', 'bot_uuid action params on_error'),
    'condition': _step('logic', 'matched error', 'cases', 'cases'),
    'remember': _step('logic', 'value', 'scope items'),
    'set': _step('logic', '', 'items'),
    'transform': _step('logic', 'value', 'mode input rows fallback find with separator position digits op by format'),
    'reply': _step('action', 'sent', 'content'),
    'send': _step('action', 'sent', 'bot_uuid target_type target_id content'),
    'http': _step('action', 'status body json error', 'method url headers body timeout on_error'),
    'handoff': _step('action', config='target_type target_uuid text', terminal=True),
}


def _strings(value, path='config'):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, (list, dict)):
        for key, item in enumerate(value) if isinstance(value, list) else value.items():
            yield from _strings(item, f'{path}.{key}')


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
    activity = graph.get('activity', {})
    if not isinstance(activity, dict) or any(
        key in activity and not isinstance(activity[key], bool)
        for key in ('activity-enabled', 'activity-tool', 'activity-knowledge', 'activity-show-source')
    ):
        issue('invalid_graph', field='activity')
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
        if ident in nodes or ident in ('memory', 'now', 'trigger', '_render_budget', '_words', '_json'):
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
            'extract': ('model_uuid', 'fields'),
            'classify': ('model_uuid',),
            'http': ('url',),
            'knowledge': ('kb_uuid', 'query'),
            'code': ('code',),
            'tts': ('model_uuid', 'text'),
            'asr': ('model_uuid', 'voice'),
            'platform': ('action',),
            'random': ('mode',) if config.get('mode') == 'number' else ('mode', 'items'),
            'reply': () if config.get('text') else ('content',),
            'send': ('target_type', 'target_id') if config.get('text') else ('target_type', 'target_id', 'content'),
            'handoff': ('target_type', 'target_uuid'),
            'remember': ('items',),
            'set': ('items',),
            'transform': ('mode',) if config.get('mode') == 'date' else ('mode', 'input'),
            'condition': ('cases',),
        }
        for key in required.get(kind, ()):
            if not config.get(key):
                issue('required_missing', ident, key)
        model = config.get('model_uuid')
        if models is not None and isinstance(model, str) and model and '{{' not in model and model not in models:
            issue('model_not_found', ident, 'model_uuid')
        target = config.get('target_uuid')
        if (
            targets is not None
            and isinstance(target, str)
            and target
            and '{{' not in target
            and (config.get('target_type'), target) not in targets
        ):
            issue('target_not_found', ident, 'target_uuid')
        group = CATALOG[kind]['branches']
        if group != 'none':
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
                        or (kind == 'classify' and not row.get('label'))
                    ):
                        issue('empty_category' if kind == 'classify' else 'branch_unknown', ident, group)
                    else:
                        branches[ident].add(key)
        if kind in ('extract', 'remember', 'set'):
            key = 'fields' if kind == 'extract' else 'items'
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
    trigger_outputs = set(CATALOG['start']['outputs'])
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
        for path, text in _strings(node['config']):
            if node['type'] == 'code' and path == 'config.code':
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
                if source == 'trigger':
                    continue
                if source not in ancestors[ident]:
                    issue('ref_not_upstream', ident, path)
                elif may_be_empty(source, ident):
                    issue('ref_maybe_empty', ident, path, severity='warning')
            for source, key in refs:
                known = (
                    trigger_outputs if source == 'trigger' else outputs[source] if source in ancestors[ident] else None
                )
                if known is not None and key not in known:
                    issue('ref_unknown_key', ident, path, severity='warning' if key is None else 'error')
    # A step no start leads to never runs, so its problems never block a run.
    for entry in issues:
        if entry.get('node_id') in nodes and entry['node_id'] not in runnable and entry['code'] != 'cycle':
            entry['severity'] = 'warning'
    return issues
