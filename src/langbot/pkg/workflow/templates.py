"""The workflow template namespace contains only step outputs, memory and time."""

import json
import random
import re
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from functools import lru_cache

from jinja2 import ChainableUndefined, TemplateError, meta, nodes, pass_context
from jinja2.sandbox import ImmutableSandboxedEnvironment

from .values import text


class StepEnvironment(ImmutableSandboxedEnvironment):
    def getattr(self, obj, attribute):
        if isinstance(obj, Mapping):
            return obj.get(attribute, self.undefined(name=attribute))
        return super().getattr(obj, attribute)

    def is_safe_callable(self, obj):
        return False


SINGLE = re.compile(r'\s*\{\{\s*([^\s{}()\[\]|+*/%~<>=!,:\'"-]+)\s*\}\}\s*')


def single_reference(item):
    """The path of a template that is one plain ``{{ step.key }}`` and nothing else."""
    match = SINGLE.fullmatch(item)
    head, *rest = match.group(1).split('.') if match else ['']
    if not rest or head == 'now' or head.startswith('_') or not head.isidentifier():
        return None
    return match.group(1) if all(part.isidentifier() or part.isdecimal() for part in rest) else None


@pass_context
def plain(context, value):
    words = context.get('_words')
    if value is None or (isinstance(value, bool) and words):
        return 'null' if value is None and context.get('_json') else text(value, words)
    if isinstance(value, (dict, list, bool)) or value is None:
        return json.dumps(value, ensure_ascii=False)
    return value


environment = StepEnvironment(undefined=ChainableUndefined, finalize=plain)
environment.globals.clear()


@pass_context
def bounded_items(context, values):
    for item in values:
        budget = context['_render_budget']
        budget[0] -= 1
        if budget[0] < 0 or time.monotonic() > budget[1]:
            raise TemplateError('Template exceeded its render limit')
        yield item


environment.filters = {
    '_bounded_items': bounded_items,
    'json': lambda value: json.dumps(value, ensure_ascii=False),
    'date': lambda value, fmt: value.strftime(fmt) if isinstance(value, datetime) else '',
    'random': lambda values: random.choice(values) if values else '',
    'truncate': environment.filters['truncate'],
    'length': len,
    'default': environment.filters['default'],
}


@lru_cache(maxsize=256)
def compile_template(text):
    return compile_sandboxed(text, environment)


def compile_sandboxed(text, sandbox):
    if len(text) > 100_000:
        raise TemplateError('Template is too long')
    tree = sandbox.parse(text)
    forbidden = (
        nodes.Call,
        nodes.CallBlock,
        nodes.Macro,
        nodes.Import,
        nodes.FromImport,
        nodes.Include,
        nodes.Extends,
        nodes.Mul,
        nodes.Pow,
        nodes.Mod,
        nodes.Assign,
        nodes.AssignBlock,
        nodes.FilterBlock,
        nodes.Block,
    )
    if next(tree.find_all(forbidden), None) is not None:
        raise TemplateError('Unsupported workflow template operation')
    names = meta.find_undeclared_variables(tree)
    refs = []
    for access in tree.find_all((nodes.Getattr, nodes.Getitem)):
        if isinstance(access.node, nodes.Name) and access.node.name in names:
            key = (
                access.attr
                if isinstance(access, nodes.Getattr)
                else access.arg.value
                if isinstance(access.arg, nodes.Const)
                else None
            )
            refs.append((access.node.name, key))
    for loop in tree.find_all(nodes.For):
        if loop.recursive:
            raise TemplateError('Recursive workflow template loops are not supported')
        loop.iter = nodes.Filter(loop.iter, '_bounded_items', [], [], None, None, lineno=loop.lineno)
    return names, refs, sandbox.from_string(tree)


def references(text):
    names, refs, _ = compile_template(text)
    return names - {'memory', 'now'}, refs


def lookup(path, context):
    """The value behind a plain reference, or None."""
    value = context
    for key in path.split('.'):
        if isinstance(value, Mapping):
            value = value.get(key)
        elif isinstance(value, list) and key.isdigit():
            value = value[int(key)] if int(key) < len(value) else None
        else:
            return None
    return value


def render(value, results, memory, now=None, *, native=(), words=None, as_json=False):
    """Fill in references. Under the ``native`` config keys a lone reference keeps its type."""
    context = {**results, 'memory': memory, 'now': now or datetime.now(timezone.utc)}
    context.update(_words=words, _json=as_json)
    deadline = time.monotonic() + 1
    context['_render_budget'] = [10_000, deadline]
    remaining = 100_000

    def field(item, typed=False):
        nonlocal remaining
        if isinstance(item, list):
            return [field(part, typed) for part in item]
        if isinstance(item, dict):
            return {key: field(part, typed) for key, part in item.items()}
        if not isinstance(item, str):
            return item
        if not any(mark in item for mark in ('{{', '{%', '{#')):
            return item
        path = single_reference(item) if typed else None
        if path:
            found = lookup(path, context)
            if found is None or isinstance(found, (bool, int, float)):
                return found
            if isinstance(found, (list, dict)):
                found = json.dumps(found, ensure_ascii=False)
                remaining -= len(found)
                if remaining < 0:
                    raise TemplateError('Template exceeded its render limit')
                return json.loads(found)
        _, _, template = compile_template(item)
        chunks = []
        for chunk in template.generate(context):
            remaining -= len(chunk)
            if remaining < 0 or time.monotonic() > deadline:
                raise TemplateError('Template exceeded its render limit')
            chunks.append(chunk)
        return ''.join(chunks)

    if isinstance(value, dict) and native:
        return {key: field(item, key in native) for key, item in value.items()}
    return field(value)
