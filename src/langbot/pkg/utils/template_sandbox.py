import time
from collections.abc import Mapping
from jinja2 import TemplateError, meta, nodes, pass_context
from jinja2.sandbox import ImmutableSandboxedEnvironment


class StepEnvironment(ImmutableSandboxedEnvironment):
    def getattr(self, obj, attribute):
        if isinstance(obj, Mapping):
            return obj.get(attribute, self.undefined(name=attribute))
        return super().getattr(obj, attribute)

    def is_safe_callable(self, obj):
        return False


@pass_context
def bounded_items(context, values):
    for item in values:
        budget = context['_render_budget']
        budget[0] -= 1
        if budget[0] < 0 or time.monotonic() > budget[1]:
            raise TemplateError('Template exceeded its render limit')
        yield item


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
