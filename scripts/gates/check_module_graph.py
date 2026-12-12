"""Enforce the declarative runtime dependency graph for src/langbot/pkg/.

Inspired by Tach / architectural fitness functions, this zero-dependency static gate:
1. Requires every top-level package under ``src/langbot/pkg/`` to be explicitly declared in
   ``scripts/gates/module_graph.json``.
2. Enforces layer direction: ``depends_on`` may only declare same-layer or downward
   dependencies; historical upward edges live in shrink-only ``legacy_upward_depends_on``.
3. Checks imports and literal ``importlib.import_module`` or ``__import__`` calls (outside ``if TYPE_CHECKING:``
   and frozen Alembic migrations) against ``depends_on`` and ``legacy_upward_depends_on``,
   and fails automatically if any ``legacy_upward_depends_on`` edge becomes unused so debt
   only shrinks.
4. Enforces ``private_submodules`` ("Hide internals"): external modules cannot import
   hidden internal subpackages (such as ``langbot.pkg.persistence.databases`` or
   ``langbot.pkg.persistence.migrations``) even when depending on the parent package.
5. Supports ``--strict`` to flag unused declared ``depends_on`` edges and ``--mermaid`` to
   export a Mermaid architecture graph.
6. Validates ``legacy_upward_readiness`` metadata for every ``legacy_upward_depends_on``
   edge (hard invariant: ``refactor_admitted=true`` requires ``coverage_tier="sufficient"``
   and ``mutation_status="verified"``) and supports ``--check-refactor-admission`` to verify
   that removed legacy upward edges were admitted on the base baseline.
7. In opted-in packages, restrict service lookups to the files and attributes
   declared under ``application_service_access``, even when no import is involved.
"""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from importlib.util import resolve_name
import json
from pathlib import Path
import subprocess
import sys
import tokenize


DEFAULT_GRAPH = Path(__file__).with_name('module_graph.json')
EXEMPT_PREFIXES = ('src/langbot/pkg/persistence/alembic/versions/',)
VALID_COVERAGE_TIERS = frozenset({'sufficient', 'partial', 'none'})
VALID_MUTATION_STATUSES = frozenset({'not_run', 'pending_gaps', 'verified'})


@dataclass(frozen=True)
class GraphViolation:
    path: str
    line: int
    code: str
    detail: str
    guidance: str

    def format(self) -> str:
        return f'{self.path}:{self.line}: {self.code} {self.detail} -> {self.guidance}'


def _parse_graph(raw: object, source_label: str) -> dict:
    if not isinstance(raw, dict) or not isinstance(raw.get('modules'), dict):
        raise ValueError(f'Invalid module graph schema: {source_label}')
    layers = set(raw.get('layers', []))
    modules = raw['modules']
    for name, spec in modules.items():
        if not isinstance(spec, dict):
            raise ValueError(f'Module {name!r} spec must be an object')
        if layers and spec.get('layer') not in layers:
            raise ValueError(f'Module {name!r} has unknown layer {spec.get("layer")!r}')
        access = spec.get('application_service_access', {})
        if not isinstance(access, dict) or any(
            not isinstance(names, list) or not all(isinstance(item, str) for item in names) for names in access.values()
        ):
            raise ValueError(f'Module {name!r} application_service_access must map file paths to service names')
        for field in ('depends_on', 'legacy_upward_depends_on'):
            deps = spec.get(field, [])
            if not isinstance(deps, list):
                raise ValueError(f'Module {name!r} field {field!r} must be a list')
            for dep in deps:
                if dep == name:
                    raise ValueError(f'Module {name!r} must not list itself in {field}')
                if dep not in modules:
                    raise ValueError(f'Module {name!r} {field} references unknown module {dep!r}')
    return raw


def load_graph(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding='utf-8'))
    return _parse_graph(raw, str(path))


def load_graph_from_ref_or_path(root: Path, graph_path: Path, base_spec: str) -> dict:
    candidate = Path(base_spec)
    if candidate.is_file():
        return load_graph(candidate)

    try:
        rel_graph = graph_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        rel_graph = 'scripts/gates/module_graph.json'

    proc = subprocess.run(
        ['git', '-C', str(root), 'show', f'{base_spec}:{rel_graph}'],
        capture_output=True,
        text=True,
    )
    if proc.returncode and rel_graph == 'scripts/gates/module_graph.json':
        # Base refs can predate the relocation of the gate manifests.
        legacy = subprocess.run(
            ['git', '-C', str(root), 'show', f'{base_spec}:scripts/module_graph.json'],
            capture_output=True,
            text=True,
        )
        if legacy.returncode == 0:
            proc = legacy
            rel_graph = 'scripts/module_graph.json'
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f'exit code {proc.returncode}'
        raise ValueError(f'Failed to load base module graph from {base_spec!r} ({rel_graph}): {detail}')
    raw = json.loads(proc.stdout)
    return _parse_graph(raw, f'{base_spec}:{rel_graph}')


def validate_readiness(graph: dict, *, source_label: str = 'scripts/gates/module_graph.json') -> list[GraphViolation]:
    modules = graph['modules']
    violations: list[GraphViolation] = []

    for mod, spec in sorted(modules.items()):
        legacy_upward = set(spec.get('legacy_upward_depends_on', []))
        raw_readiness = spec.get('legacy_upward_readiness')

        if raw_readiness is None:
            for dep in sorted(legacy_upward):
                violations.append(
                    GraphViolation(
                        path=source_label,
                        line=1,
                        code='MISSING_LEGACY_UPWARD_READINESS',
                        detail=f'legacy upward edge `{mod} -> {dep}` is missing `legacy_upward_readiness[{dep!r}]`',
                        guidance=(
                            'declare coverage_tier, mutation_status, refactor_admitted, tests, and notes '
                            'under `legacy_upward_readiness` in scripts/gates/module_graph.json'
                        ),
                    )
                )
            continue

        if not isinstance(raw_readiness, dict):
            violations.append(
                GraphViolation(
                    path=source_label,
                    line=1,
                    code='INVALID_LEGACY_UPWARD_READINESS',
                    detail=f'module `{mod}` `legacy_upward_readiness` must be a JSON object',
                    guidance='map each target in `legacy_upward_depends_on` to a readiness object',
                )
            )
            continue

        readiness_keys = set(raw_readiness.keys())
        for dep in sorted(legacy_upward - readiness_keys):
            violations.append(
                GraphViolation(
                    path=source_label,
                    line=1,
                    code='MISSING_LEGACY_UPWARD_READINESS',
                    detail=f'legacy upward edge `{mod} -> {dep}` is missing `legacy_upward_readiness[{dep!r}]`',
                    guidance='add matching readiness metadata for every `legacy_upward_depends_on` edge',
                )
            )

        for dep in sorted(readiness_keys - legacy_upward):
            violations.append(
                GraphViolation(
                    path=source_label,
                    line=1,
                    code='ORPHAN_LEGACY_UPWARD_READINESS',
                    detail=f'orphan readiness entry `{mod} -> {dep}` is not listed in `legacy_upward_depends_on`',
                    guidance='remove obsolete entries from `legacy_upward_readiness` when debt is removed',
                )
            )

        for dep in sorted(legacy_upward & readiness_keys):
            entry = raw_readiness[dep]
            if not isinstance(entry, dict):
                violations.append(
                    GraphViolation(
                        path=source_label,
                        line=1,
                        code='INVALID_LEGACY_UPWARD_READINESS',
                        detail=f'readiness entry `{mod} -> {dep}` must be a JSON object',
                        guidance='provide coverage_tier, mutation_status, refactor_admitted, tests, and notes',
                    )
                )
                continue

            tier = entry.get('coverage_tier')
            if not isinstance(tier, str) or tier not in VALID_COVERAGE_TIERS:
                violations.append(
                    GraphViolation(
                        path=source_label,
                        line=1,
                        code='INVALID_LEGACY_UPWARD_READINESS',
                        detail=(
                            f'readiness entry `{mod} -> {dep}` has invalid `coverage_tier` {tier!r} '
                            f'(expected one of {sorted(VALID_COVERAGE_TIERS)})'
                        ),
                        guidance='set `coverage_tier` to `sufficient`, `partial`, or `none`',
                    )
                )

            mutation_status = entry.get('mutation_status')
            if not isinstance(mutation_status, str) or mutation_status not in VALID_MUTATION_STATUSES:
                violations.append(
                    GraphViolation(
                        path=source_label,
                        line=1,
                        code='INVALID_LEGACY_UPWARD_READINESS',
                        detail=(
                            f'readiness entry `{mod} -> {dep}` has invalid `mutation_status` {mutation_status!r} '
                            f'(expected one of {sorted(VALID_MUTATION_STATUSES)})'
                        ),
                        guidance='set `mutation_status` to `not_run`, `pending_gaps`, or `verified`',
                    )
                )

            admitted = entry.get('refactor_admitted')
            if not isinstance(admitted, bool):
                violations.append(
                    GraphViolation(
                        path=source_label,
                        line=1,
                        code='INVALID_LEGACY_UPWARD_READINESS',
                        detail=f'readiness entry `{mod} -> {dep}` `refactor_admitted` must be a boolean',
                        guidance='set `refactor_admitted` to true or false',
                    )
                )
            elif admitted and not (tier == 'sufficient' and mutation_status == 'verified'):
                violations.append(
                    GraphViolation(
                        path=source_label,
                        line=1,
                        code='INVALID_REFACTOR_ADMISSION',
                        detail=(
                            f'readiness entry `{mod} -> {dep}` sets `refactor_admitted=true` with '
                            f'coverage_tier={tier!r}, mutation_status={mutation_status!r}'
                        ),
                        guidance=(
                            '`refactor_admitted=true` is only valid when `coverage_tier == "sufficient"` '
                            'and `mutation_status == "verified"`'
                        ),
                    )
                )

            tests = entry.get('tests')
            if not isinstance(tests, list) or not all(isinstance(t, str) and t.strip() for t in tests):
                violations.append(
                    GraphViolation(
                        path=source_label,
                        line=1,
                        code='INVALID_LEGACY_UPWARD_READINESS',
                        detail=f'readiness entry `{mod} -> {dep}` `tests` must be a list of non-empty strings',
                        guidance='list verifying test paths under `tests/` (or `[]` when none exist)',
                    )
                )

            notes = entry.get('notes')
            if not isinstance(notes, str):
                violations.append(
                    GraphViolation(
                        path=source_label,
                        line=1,
                        code='INVALID_LEGACY_UPWARD_READINESS',
                        detail=f'readiness entry `{mod} -> {dep}` `notes` must be a string',
                        guidance='provide concise readiness/gap notes as a string',
                    )
                )

    violations.sort(key=lambda item: (item.path, item.line, item.code, item.detail))
    return violations


def check_refactor_admission(base_graph: dict, target_graph: dict) -> list[GraphViolation]:
    violations: list[GraphViolation] = []
    violations.extend(validate_readiness(base_graph, source_label='base:scripts/gates/module_graph.json'))
    violations.extend(validate_readiness(target_graph, source_label='target:scripts/gates/module_graph.json'))
    if violations:
        return violations

    base_edges: dict[tuple[str, str], dict] = {}
    for mod, spec in sorted(base_graph['modules'].items()):
        readiness = spec.get('legacy_upward_readiness', {})
        for dep in sorted(spec.get('legacy_upward_depends_on', [])):
            base_edges[(mod, dep)] = readiness[dep]

    target_edges: set[tuple[str, str]] = set()
    for mod, spec in sorted(target_graph['modules'].items()):
        for dep in spec.get('legacy_upward_depends_on', []):
            target_edges.add((mod, dep))

    for mod, dep in sorted(base_edges.keys()):
        if (mod, dep) in target_edges:
            continue
        entry = base_edges[(mod, dep)]
        if not (
            entry['refactor_admitted'] is True
            and entry['coverage_tier'] == 'sufficient'
            and entry['mutation_status'] == 'verified'
        ):
            violations.append(
                GraphViolation(
                    path='scripts/gates/module_graph.json',
                    line=1,
                    code='UNADMITTED_REFACTOR',
                    detail=(
                        f'removed legacy upward edge `{mod} -> {dep}` is not admitted in base '
                        f'(coverage_tier={entry["coverage_tier"]!r}, '
                        f'mutation_status={entry["mutation_status"]!r}, '
                        f'refactor_admitted={entry["refactor_admitted"]})'
                    ),
                    guidance=(
                        'finish characterization tests + mutation verification and land `refactor_admitted: true` '
                        'in the base graph before refactoring this edge'
                    ),
                )
            )

    violations.sort(key=lambda item: (item.path, item.line, item.code, item.detail))
    return violations


def summarize_readiness(graph: dict) -> dict:
    by_tier = {tier: 0 for tier in sorted(VALID_COVERAGE_TIERS)}
    by_mutation = {status: 0 for status in sorted(VALID_MUTATION_STATUSES)}
    admitted = 0
    total = 0
    for mod, spec in sorted(graph['modules'].items()):
        readiness = spec.get('legacy_upward_readiness', {})
        for dep in sorted(spec.get('legacy_upward_depends_on', [])):
            entry = readiness.get(dep)
            if not isinstance(entry, dict):
                continue
            total += 1
            tier = entry.get('coverage_tier')
            if tier in by_tier:
                by_tier[tier] += 1
            status = entry.get('mutation_status')
            if status in by_mutation:
                by_mutation[status] += 1
            if entry.get('refactor_admitted') is True:
                admitted += 1
    return {
        'total': total,
        'by_coverage_tier': by_tier,
        'by_mutation_status': by_mutation,
        'refactor_admitted': admitted,
    }


def discover_packages(root: Path) -> set[str]:
    pkg_root = root / 'src' / 'langbot' / 'pkg'
    if not pkg_root.exists():
        return set()
    return {entry.name for entry in pkg_root.iterdir() if entry.is_dir() and not entry.name.startswith(('__', '.'))}


def _service_lookups(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Check member names independently of the receiver, including aliases of the app."""

    def attribute_dict(expr):
        return (isinstance(expr, ast.Attribute) and expr.attr == '__dict__') or (
            isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == 'vars'
        )

    for node in ast.walk(tree):
        name = None
        if isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if (
                node.func.id in {'getattr', 'hasattr'}
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
            ):
                name = node.args[1].value
        elif isinstance(node, ast.Subscript) and attribute_dict(node.value) and isinstance(node.slice, ast.Constant):
            name = node.slice.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'get':
            if attribute_dict(node.func.value) and node.args and isinstance(node.args[0], ast.Constant):
                name = node.args[0].value
        if isinstance(name, str) and name.endswith(('_mgr', '_service', '_connector')):
            yield node.lineno, name


def _collect_type_checking_nodes(tree: ast.AST) -> set[int]:
    guarded: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        is_tc = (isinstance(test, ast.Name) and test.id == 'TYPE_CHECKING') or (
            isinstance(test, ast.Attribute) and test.attr == 'TYPE_CHECKING'
        )
        if is_tc:
            for stmt in node.body:
                for sub in ast.walk(stmt):
                    guarded.add(id(sub))
    return guarded


def _resolve_import_targets(rel_path: str, node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    module = node.module or ''
    if node.level > 0:
        parts = Path(rel_path).parts
        pkg_parts = list(parts[1:-1]) if parts and parts[0] == 'src' else list(parts[:-1])
        keep = max(0, len(pkg_parts) - (node.level - 1))
        base = pkg_parts[:keep]
        if module:
            base.append(module)
        full_mod = '.'.join(base)
    else:
        full_mod = module
    targets: list[str] = []
    for alias in node.names:
        targets.append(f'{full_mod}.{alias.name}' if full_mod else alias.name)
    return targets or ([full_mod] if full_mod else [])


def _runtime_imports(rel_path: str, tree: ast.AST) -> Iterator[tuple[int, list[str]]]:
    guarded = _collect_type_checking_nodes(tree)
    loaders = set()
    for node in ast.walk(tree):
        if id(node) in guarded or not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        yield node.lineno, _resolve_import_targets(rel_path, node)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'importlib':
                    loaders.add(f'{alias.asname or alias.name}.import_module')
                elif alias.name.startswith('importlib.') and not alias.asname:
                    loaders.add('importlib.import_module')
        elif node.level == 0 and node.module == 'importlib':
            loaders.update(alias.asname or alias.name for alias in node.names if alias.name == 'import_module')

    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or id(call) in guarded:
            continue
        builtin = isinstance(call.func, ast.Name) and call.func.id == '__import__'
        if not builtin and (not loaders or ast.unparse(call.func) not in loaders):
            continue
        keywords = {arg.arg: arg.value for arg in call.keywords}
        name = call.args[0] if call.args else keywords.get('name')
        if not isinstance(name, ast.Constant) or not isinstance(name.value, str):
            continue
        target = name.value
        if builtin:
            # A relative __import__ also depends on the caller's globals.
            level = call.args[4] if len(call.args) > 4 else keywords.get('level')
            if level is not None and not (isinstance(level, ast.Constant) and level.value == 0):
                continue
        if target.startswith('.'):
            package = call.args[1] if len(call.args) > 1 else keywords.get('package')
            if isinstance(package, ast.Name) and package.id == '__package__':
                base = '.'.join(Path(rel_path).parts[1:-1])
            elif isinstance(package, ast.Constant) and isinstance(package.value, str):
                base = package.value
            else:
                continue
            try:
                target = resolve_name(target, base)
            except ImportError:
                continue
        yield call.lineno, [target]


def check_repo(
    root: Path,
    graph: dict,
) -> tuple[list[GraphViolation], dict[str, set[str]], list[str]]:
    modules = graph['modules']
    layer_rank = {layer: idx for idx, layer in enumerate(graph.get('layers', []))}
    actual_pkgs = discover_packages(root)
    declared_pkgs = set(modules.keys())

    violations: list[GraphViolation] = []
    for missing in sorted(actual_pkgs - declared_pkgs):
        violations.append(
            GraphViolation(
                path=f'src/langbot/pkg/{missing}',
                line=1,
                code='UNREGISTERED_MODULE',
                detail=f'top-level package `langbot.pkg.{missing}` is not declared in module_graph.json',
                guidance='declare its layer and allowed `depends_on` in scripts/gates/module_graph.json',
            )
        )
    for ghost in sorted(declared_pkgs - actual_pkgs):
        violations.append(
            GraphViolation(
                path='scripts/gates/module_graph.json',
                line=1,
                code='STALE_DECLARED_MODULE',
                detail=f'declared module `langbot.pkg.{ghost}` does not exist under src/langbot/pkg/',
                guidance='remove obsolete entry from scripts/gates/module_graph.json',
            )
        )

    for mod, spec in sorted(modules.items()):
        src_layer = spec.get('layer', 'unknown')
        src_rank = layer_rank.get(src_layer)
        depends_on = set(spec.get('depends_on', []))
        legacy_upward = set(spec.get('legacy_upward_depends_on', []))

        for dep in sorted(depends_on):
            dep_layer = modules[dep].get('layer', 'unknown')
            dep_rank = layer_rank.get(dep_layer)
            if src_rank is not None and dep_rank is not None and dep_rank > src_rank:
                violations.append(
                    GraphViolation(
                        path='scripts/gates/module_graph.json',
                        line=1,
                        code='UPWARD_DEPENDENCY_IN_DEPENDS_ON',
                        detail=(
                            f'`{mod}` ({src_layer}) declares upward dependency `{dep}` ({dep_layer}) in `depends_on`'
                        ),
                        guidance=(
                            'do not add upward runtime dependencies to `depends_on`; use '
                            '`if typing.TYPE_CHECKING:` or invert/extract shared contracts'
                        ),
                    )
                )

        for dep in sorted(legacy_upward):
            dep_layer = modules[dep].get('layer', 'unknown')
            dep_rank = layer_rank.get(dep_layer)
            if dep in depends_on:
                violations.append(
                    GraphViolation(
                        path='scripts/gates/module_graph.json',
                        line=1,
                        code='INVALID_LEGACY_UPWARD_EDGE',
                        detail=f'`{mod} -> {dep}` is duplicated in both `depends_on` and `legacy_upward_depends_on`',
                        guidance=(
                            'keep same/downward edges only in `depends_on` and historical upward edges '
                            'only in `legacy_upward_depends_on`'
                        ),
                    )
                )
            elif src_rank is not None and dep_rank is not None and dep_rank <= src_rank:
                violations.append(
                    GraphViolation(
                        path='scripts/gates/module_graph.json',
                        line=1,
                        code='INVALID_LEGACY_UPWARD_EDGE',
                        detail=(
                            f'`{mod}` ({src_layer}) -> `{dep}` ({dep_layer}) is not an upward dependency '
                            f'and must not be listed in `legacy_upward_depends_on`'
                        ),
                        guidance='move valid same-layer or downward dependencies to `depends_on`',
                    )
                )

    violations.extend(validate_readiness(graph))

    observed_edges: dict[str, set[str]] = defaultdict(set)
    pkg_root = root / 'src' / 'langbot' / 'pkg'
    if pkg_root.exists():
        for path in sorted(pkg_root.rglob('*.py')):
            if path.is_symlink():
                continue
            rel_path = path.relative_to(root).as_posix()
            if rel_path.startswith(EXEMPT_PREFIXES):
                continue
            parts = Path(rel_path).parts
            if len(parts) < 5:
                continue
            src_mod = parts[3]
            if src_mod not in modules:
                continue
            allowed_deps = set(modules[src_mod].get('depends_on', [])) | set(
                modules[src_mod].get('legacy_upward_depends_on', [])
            )

            with tokenize.open(path) as handle:
                source = handle.read()
            tree = ast.parse(source, filename=rel_path)

            access = modules[src_mod].get('application_service_access')
            if access is not None:
                allowed_services = access.get('/'.join(parts[4:]), [])
                for line, name in _service_lookups(tree):
                    if name not in allowed_services:
                        violations.append(
                            GraphViolation(
                                path=rel_path,
                                line=line,
                                code='IMPLICIT_SERVICE_DEPENDENCY',
                                detail=f'`{src_mod}` looks up `{name}` outside its declared boundary',
                                guidance='inject a narrow interface from Core instead of looking up application services',
                            )
                        )

            for line, targets in _runtime_imports(rel_path, tree):
                seen_on_stmt: set[tuple[str, str | None]] = set()
                for target in targets:
                    if not target.startswith('langbot.pkg.'):
                        continue
                    segments = target.split('.')
                    if len(segments) < 3:
                        continue
                    tgt_mod = segments[2]
                    if tgt_mod == src_mod or tgt_mod not in modules:
                        continue
                    submod = segments[3] if len(segments) >= 4 else None
                    observed_edges[src_mod].add(tgt_mod)

                    if tgt_mod not in allowed_deps and (tgt_mod, None) not in seen_on_stmt:
                        seen_on_stmt.add((tgt_mod, None))
                        src_layer = modules[src_mod].get('layer', 'unknown')
                        tgt_layer = modules[tgt_mod].get('layer', 'unknown')
                        src_rank = layer_rank.get(src_layer)
                        tgt_rank = layer_rank.get(tgt_layer)
                        if src_rank is not None and tgt_rank is not None and tgt_rank > src_rank:
                            guidance = (
                                'upward runtime dependencies are forbidden; use `if typing.TYPE_CHECKING:` '
                                'for type-only imports or extract shared contracts to a lower layer '
                                '(never add new entries to `legacy_upward_depends_on`)'
                            )
                        else:
                            guidance = (
                                'keep dependencies aligned with the architecture graph, use '
                                '`if typing.TYPE_CHECKING:` for type-only imports, or explicitly '
                                'review and update `depends_on` in scripts/gates/module_graph.json'
                            )
                        violations.append(
                            GraphViolation(
                                path=rel_path,
                                line=line,
                                code='FORBIDDEN_MODULE_EDGE',
                                detail=(
                                    f'`langbot.pkg.{src_mod}` ({src_layer}) must not depend at runtime '
                                    f'on `langbot.pkg.{tgt_mod}` ({tgt_layer}) via `{target}`'
                                ),
                                guidance=guidance,
                            )
                        )

                    private_subs = set(modules[tgt_mod].get('private_submodules', []))
                    if submod in private_subs and (tgt_mod, submod) not in seen_on_stmt:
                        seen_on_stmt.add((tgt_mod, submod))
                        violations.append(
                            GraphViolation(
                                path=rel_path,
                                line=line,
                                code='PRIVATE_SUBMODULE_IMPORT',
                                detail=(
                                    f'`langbot.pkg.{src_mod}` imported hidden internal submodule '
                                    f'`langbot.pkg.{tgt_mod}.{submod}`'
                                ),
                                guidance=f'use public interfaces of `langbot.pkg.{tgt_mod}` instead',
                            )
                        )

    unused_edges: list[str] = []
    for mod, spec in sorted(modules.items()):
        for dep in sorted(spec.get('depends_on', [])):
            if dep not in observed_edges.get(mod, set()):
                unused_edges.append(f'{mod} -> {dep}')
        for dep in sorted(spec.get('legacy_upward_depends_on', [])):
            if dep not in observed_edges.get(mod, set()):
                violations.append(
                    GraphViolation(
                        path='scripts/gates/module_graph.json',
                        line=1,
                        code='STALE_LEGACY_UPWARD_EDGE',
                        detail=f'legacy upward dependency `{mod} -> {dep}` is no longer imported at runtime',
                        guidance=(
                            'remove it from `legacy_upward_depends_on` in scripts/gates/module_graph.json '
                            'to ratchet down debt'
                        ),
                    )
                )

    violations.sort(key=lambda item: (item.path, item.line, item.code, item.detail))
    return violations, observed_edges, unused_edges


def render_mermaid(graph: dict) -> str:
    lines = ['flowchart LR']
    by_layer: dict[str, list[str]] = defaultdict(list)
    for mod, spec in sorted(graph['modules'].items()):
        by_layer[spec['layer']].append(mod)
    for layer in graph.get('layers', sorted(by_layer)):
        mods = by_layer.get(layer, [])
        if not mods:
            continue
        lines.append(f'  subgraph {layer}')
        for mod in mods:
            lines.append(f'    {mod}')
        lines.append('  end')
    for mod, spec in sorted(graph['modules'].items()):
        for dep in sorted(spec.get('depends_on', [])):
            lines.append(f'  {mod} --> {dep}')
        for dep in sorted(spec.get('legacy_upward_depends_on', [])):
            lines.append(f'  {mod} -.-> {dep}')
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.cwd(), help='Repository root directory')
    parser.add_argument('--graph', type=Path, default=DEFAULT_GRAPH, help='Module graph JSON path')
    parser.add_argument('--strict', action='store_true', help='Also fail on unused declared depends_on edges')
    parser.add_argument('--mermaid', action='store_true', help='Print Mermaid dependency diagram and exit 0')
    parser.add_argument(
        '--check-refactor-admission',
        metavar='BASE_REF_OR_JSON',
        default=None,
        help=(
            'Verify that any legacy_upward_depends_on edge removed relative to BASE_REF_OR_JSON '
            'had refactor_admitted=true in the base graph'
        ),
    )
    args = parser.parse_args(argv)

    try:
        graph = load_graph(args.graph)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2

    if args.mermaid:
        print(render_mermaid(graph))
        return 0

    if args.check_refactor_admission is not None:
        try:
            base_graph = load_graph_from_ref_or_path(args.root.resolve(), args.graph, args.check_refactor_admission)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f'ERROR: {exc}', file=sys.stderr)
            return 2
        admission_violations = check_refactor_admission(base_graph, graph)
        if admission_violations:
            print('Module graph refactor admission violations detected:')
            for item in admission_violations:
                print('  ' + item.format())
            return 1
        return 0

    violations, _, unused_edges = check_repo(args.root.resolve(), graph)
    if violations:
        print('Module dependency graph violations detected:')
        for item in violations:
            print('  ' + item.format())
        return 1

    if args.strict and unused_edges:
        print('Unused declared module dependencies (--strict):')
        for edge in unused_edges:
            print(f'  {edge}')
        return 1

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
