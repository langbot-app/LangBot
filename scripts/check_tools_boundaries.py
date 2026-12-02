"""Enforce import direction between the tools libraries and CLI entrypoints."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import sys
import tokenize

ROOT = Path(__file__).resolve().parents[1]
LAYERS = ('regression', 'evaluation', 'entrypoints')
ENTRYPOINTS = 'tools.entrypoints'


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
    for layer in LAYERS:
        for path in sorted((root / 'tools' / layer).rglob('*.py')):
            relative = path.relative_to(root)
            package = '.'.join(relative.parent.parts)
            with tokenize.open(path) as source:
                tree = ast.parse(source.read(), filename=str(relative))
            for node in ast.walk(tree):
                for module in imported_modules(node, package):
                    if module == ENTRYPOINTS or module.startswith(ENTRYPOINTS + '.'):
                        action = (
                            'must not import other CLI entrypoints'
                            if layer == 'entrypoints'
                            else 'must not import CLI entrypoints'
                        )
                        yield f'{relative.as_posix()}:{node.lineno}: tools/{layer} {action} ({module})'
                        break


def main(root=ROOT):
    violations = list(check(root))
    if violations:
        print('\n'.join(violations), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
