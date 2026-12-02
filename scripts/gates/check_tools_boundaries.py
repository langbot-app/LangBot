"""Enforce the tools layer dependency order."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import sys
import tokenize

ROOT = Path(__file__).resolve().parents[2]
LAYERS = ('base', 'capabilities', 'cases', 'evaluation', 'runners')
REMOVED_LAYERS = ('entrypoints', 'regression')


def imported_modules(node, package):
    if isinstance(node, ast.Import):
        yield from (item.name for item in node.names)
    elif isinstance(node, ast.ImportFrom):
        module = node.module or ''
        if node.level:
            try:
                module = resolve_name('.' * node.level + module, package)
            except ImportError:
                # Python rejects relative imports beyond the top-level package.
                return
        yield module
        yield from (f'{module}.{item.name}' for item in node.names)


def check(root):
    for index, layer in enumerate(LAYERS):
        forbidden = LAYERS[index + 1 :] + REMOVED_LAYERS
        for path in sorted((root / 'tools' / layer).rglob('*.py')):
            relative = path.relative_to(root)
            package = '.'.join(relative.parent.parts)
            with tokenize.open(path) as source:
                tree = ast.parse(source.read(), filename=str(relative))
            for node in ast.walk(tree):
                for module in imported_modules(node, package):
                    package_root, _, remainder = module.partition('.')
                    target = remainder.partition('.')[0]
                    if (package_root == 'tools' and target in forbidden) or (
                        layer == 'base' and package_root == 'tests'
                    ):
                        yield f'{relative.as_posix()}:{node.lineno}: tools/{layer} must not import {module}'
                        break


def main(root=ROOT):
    violations = list(check(root))
    if violations:
        print('\n'.join(violations), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
