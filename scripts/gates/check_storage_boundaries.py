"""Enforce static storage abstraction and layer dependency boundaries across src/langbot/.

This gate prevents business and domain modules from bypassing persistence abstractions:
- ``STORAGE_DIALECT_IMPORT``: importing SQLite/PostgreSQL dialects or drivers outside
  ``src/langbot/pkg/persistence/`` (and ``pgvector_db.py``).
- ``DIALECT_NAME_BRANCH``: branching on ``.dialect.name`` outside persistence.
- ``DIALECT_SQL_FUNC``: calling dialect-specific SQLAlchemy ``func.date_trunc`` /
  ``func.json_extract`` / ``func.strftime`` outside persistence.
- ``RAW_DIALECT_SQL``: embedding dialect-specific SQL tokens (``sqlite_master``,
  ``information_schema.tables``, ``PRAGMA ...``, ``set_config('langbot.workspace_uuid'...)``)
  outside persistence.
- ``RAW_ENGINE_BYPASS``: calling ``get_db_engine().connect()/begin()`` (chained or via
  local engine variable assignment) outside persistence.
- ``LAYER_IMPORT_VIOLATION``:
  * HTTP controllers importing ``sqlalchemy*`` or ``langbot.pkg.persistence*``;
  * any non-persistence module importing ``langbot.pkg.persistence.write_admission``;
  * ``pkg/persistence/`` (excluding frozen Alembic migrations) importing upper layers at
    runtime (outside ``if TYPE_CHECKING:``).

Existing debt tracked in #3196 is recorded in ``scripts/gates/storage_boundaries_baseline.json``
as a ratchet: any new or increased violation fails immediately with replacement guidance,
while removing legacy debt prints a tightening hint (or fails under ``--strict-baseline``).
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
import tokenize


DEFAULT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASELINE = Path(__file__).resolve().with_name('storage_boundaries_baseline.json')
DEFAULT_READINESS = Path(__file__).resolve().with_name('storage_boundaries_readiness.json')

VALID_COVERAGE_TIERS = frozenset({'sufficient', 'partial', 'none'})
VALID_MUTATION_STATUSES = frozenset({'not_run', 'pending_gaps', 'verified'})
TIER_RANK = {'none': 0, 'partial': 1, 'sufficient': 2}
MUTATION_RANK = {'not_run': 0, 'pending_gaps': 1, 'verified': 2}

PERSISTENCE_PREFIX = 'src/langbot/pkg/persistence/'
PERSISTENCE_MIGRATIONS_PREFIX = 'src/langbot/pkg/persistence/alembic/versions/'
CONTROLLER_PREFIX = 'src/langbot/pkg/api/http/controller/'
LIBS_PREFIX = 'src/langbot/libs/'

ALLOWED_STORAGE_FILES = frozenset(
    {
        'src/langbot/pkg/vector/vdbs/pgvector_db.py',
        'src/langbot/pkg/vector/vdbs/chroma_fts.py',
    }
)

BANNED_STORAGE_IMPORTS: dict[str, str] = {
    'sqlalchemy.dialects.sqlite': 'use persistence dialect helpers in langbot.pkg.persistence',
    'sqlalchemy.dialects.postgresql': 'use persistence dialect helpers in langbot.pkg.persistence',
    'sqlite3': 'use persistence transaction helpers in langbot.pkg.persistence',
    'aiosqlite': 'use persistence transaction helpers in langbot.pkg.persistence',
    'asyncpg': 'use persistence transaction helpers in langbot.pkg.persistence',
    'psycopg': 'use persistence transaction helpers in langbot.pkg.persistence',
    'psycopg2': 'use persistence transaction helpers in langbot.pkg.persistence',
}

CONTROLLER_BANNED_IMPORTS: dict[str, str] = {
    'sqlalchemy': 'move SQL/ORM and DB exception handling to the Service or persistence layer',
    'langbot.pkg.persistence': 'HTTP controllers must go through Service abstractions, not persistence internals',
}

WRITE_ADMISSION_MODULE = 'langbot.pkg.persistence.write_admission'

# Persistence may only depend at runtime on foundational packages (plus itself).
PERSISTENCE_ALLOWED_PKG_DEPS = frozenset(
    {
        'persistence',
        'entity',
        'config',
        'utils',
        'i18n',
        'telemetry',
        'operation_trace',
    }
)

DIALECT_SQL_FUNCS = frozenset({'date_trunc', 'json_extract', 'strftime'})

RAW_DIALECT_SQL_RE = re.compile(
    r"\b(sqlite_master|information_schema\.tables|PRAGMA\s+\w+|set_config\s*\(\s*['\"]langbot\.workspace_uuid)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    detail: str
    guidance: str

    def format(self) -> str:
        return f'{self.path}:{self.line}: {self.rule} {self.detail} -> {self.guidance}'


def _is_storage_allowed(rel_path: str) -> bool:
    return rel_path.startswith(PERSISTENCE_PREFIX) or rel_path in ALLOWED_STORAGE_FILES


def _matches_prefix(target: str, prefix: str) -> bool:
    return target == prefix or target.startswith(prefix + '.')


def _resolve_import_from(rel_path: str, node: ast.ImportFrom) -> str:
    module = node.module or ''
    if node.level == 0:
        return module
    parts = Path(rel_path).parts
    pkg_parts = list(parts[1:-1]) if parts and parts[0] == 'src' else list(parts[:-1])
    keep = max(0, len(pkg_parts) - (node.level - 1))
    base = pkg_parts[:keep]
    if module:
        base.append(module)
    return '.'.join(base)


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


def _is_get_db_engine_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'get_db_engine'


def _match_storage_dialect_import(rel_path: str, line: int, target: str) -> Violation | None:
    if _is_storage_allowed(rel_path):
        return None
    for banned, guidance in BANNED_STORAGE_IMPORTS.items():
        if _matches_prefix(target, banned):
            return Violation(
                path=rel_path,
                line=line,
                rule='STORAGE_DIALECT_IMPORT',
                detail=f'forbidden storage/dialect import `{target}`',
                guidance=guidance,
            )
    return None


def _match_controller_import(rel_path: str, line: int, target: str) -> Violation | None:
    if not rel_path.startswith(CONTROLLER_PREFIX):
        return None
    for banned, guidance in CONTROLLER_BANNED_IMPORTS.items():
        if _matches_prefix(target, banned):
            return Violation(
                path=rel_path,
                line=line,
                rule='LAYER_IMPORT_VIOLATION',
                detail=f'HTTP controller must not import `{target}`',
                guidance=guidance,
            )
    return None


def _match_write_admission_import(rel_path: str, line: int, target: str) -> Violation | None:
    if rel_path.startswith(PERSISTENCE_PREFIX) or not _matches_prefix(target, WRITE_ADMISSION_MODULE):
        return None
    return Violation(
        path=rel_path,
        line=line,
        rule='LAYER_IMPORT_VIOLATION',
        detail=f'non-persistence module must not import `{target}`',
        guidance='use unified persistence transaction primitives in langbot.pkg.persistence',
    )


def _match_persistence_upward_import(
    rel_path: str,
    line: int,
    target: str,
    in_type_checking: bool,
) -> Violation | None:
    if (
        not rel_path.startswith(PERSISTENCE_PREFIX)
        or rel_path.startswith(PERSISTENCE_MIGRATIONS_PREFIX)
        or in_type_checking
        or not target.startswith('langbot.pkg.')
    ):
        return None
    top_pkg = target.split('.')[2]
    if top_pkg in PERSISTENCE_ALLOWED_PKG_DEPS:
        return None
    return Violation(
        path=rel_path,
        line=line,
        rule='LAYER_IMPORT_VIOLATION',
        detail=f'persistence layer runtime import of upper layer `{target}`',
        guidance='guard type-only references with `if typing.TYPE_CHECKING:` or invert the dependency',
    )


def _check_import_rules(
    rel_path: str,
    line: int,
    module_target: str | None,
    alias_targets: list[str],
    in_type_checking: bool,
    violations: list[Violation],
) -> None:
    # Evaluate each rule against the module path first so statement-level bans
    # (e.g., `from sqlalchemy import select, update` or `from ...write_admission import a, b`)
    # count once per statement instead of multiplying by symbol count. Only rules
    # that did not match the module fall back to per-alias targets (e.g.,
    # `from sqlalchemy.dialects import postgresql, sqlite` or
    # `from .....persistence import write_admission`).
    rule_matchers = (
        lambda target: _match_storage_dialect_import(rel_path, line, target),
        lambda target: _match_controller_import(rel_path, line, target),
        lambda target: _match_write_admission_import(rel_path, line, target),
        lambda target: _match_persistence_upward_import(rel_path, line, target, in_type_checking),
    )
    for match_rule in rule_matchers:
        if module_target:
            hit = match_rule(module_target)
            if hit is not None:
                violations.append(hit)
                continue
        for target in alias_targets:
            hit = match_rule(target)
            if hit is not None:
                violations.append(hit)


class _EngineBypassVisitor(ast.NodeVisitor):
    """Track local variables bound to ``get_db_engine()`` per lexical scope."""

    def __init__(self, rel_path: str, violations: list[Violation]) -> None:
        self.rel_path = rel_path
        self.violations = violations
        self._scopes: list[set[str]] = [set()]

    def _is_engine_var(self, name: str) -> bool:
        return any(name in scope for scope in reversed(self._scopes))

    def _bind_name(self, name: str, is_engine: bool) -> None:
        if is_engine:
            self._scopes[-1].add(name)
        else:
            self._scopes[-1].discard(name)

    def _visit_scoped(self, node: ast.AST) -> None:
        self._scopes.append(set())
        self.generic_visit(node)
        self._scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scoped(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scoped(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scoped(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        is_engine = _is_get_db_engine_call(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self._bind_name(target.id, is_engine)
            else:
                self.visit(target)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self.visit(node.value)
            is_engine = _is_get_db_engine_call(node.value)
            if isinstance(node.target, ast.Name):
                self._bind_name(node.target.id, is_engine)
                return
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr in ('connect', 'begin'):
            recv = node.func.value
            if _is_get_db_engine_call(recv):
                self.violations.append(
                    Violation(
                        path=self.rel_path,
                        line=node.lineno,
                        rule='RAW_ENGINE_BYPASS',
                        detail=f'direct `get_db_engine().{node.func.attr}()` bypasses persistence abstraction',
                        guidance='use `persistence_mgr.tenant_uow(...)` or a persistence transaction helper',
                    )
                )
            elif isinstance(recv, ast.Name) and self._is_engine_var(recv.id):
                self.violations.append(
                    Violation(
                        path=self.rel_path,
                        line=node.lineno,
                        rule='RAW_ENGINE_BYPASS',
                        detail=f'`{recv.id}.{node.func.attr}()` via `get_db_engine()` bypasses persistence abstraction',
                        guidance='use `persistence_mgr.tenant_uow(...)` or a persistence transaction helper',
                    )
                )
        self.generic_visit(node)


def scan_file(rel_path: str, source: str) -> list[Violation]:
    tree = ast.parse(source, filename=rel_path)
    tc_nodes = _collect_type_checking_nodes(tree)
    violations: list[Violation] = []
    storage_allowed = _is_storage_allowed(rel_path)

    for node in ast.walk(tree):
        in_tc = id(node) in tc_nodes
        if isinstance(node, ast.Import):
            for alias in node.names:
                _check_import_rules(rel_path, node.lineno, alias.name, [], in_tc, violations)
        elif isinstance(node, ast.ImportFrom):
            full_mod = _resolve_import_from(rel_path, node)
            alias_targets = [
                f'{full_mod}.{alias.name}' if full_mod else alias.name for alias in node.names if alias.name != '*'
            ]
            _check_import_rules(rel_path, node.lineno, full_mod or None, alias_targets, in_tc, violations)
        elif not storage_allowed and isinstance(node, ast.Attribute):
            if node.attr == 'name' and isinstance(node.value, ast.Attribute) and node.value.attr == 'dialect':
                violations.append(
                    Violation(
                        path=rel_path,
                        line=node.lineno,
                        rule='DIALECT_NAME_BRANCH',
                        detail='direct `.dialect.name` inspection outside persistence layer',
                        guidance='move dialect-specific SQL/behavior behind a helper in langbot.pkg.persistence',
                    )
                )
        elif not storage_allowed and isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in DIALECT_SQL_FUNCS:
                recv = node.func.value
                is_sa_func = (isinstance(recv, ast.Name) and recv.id == 'func') or (
                    isinstance(recv, ast.Attribute) and recv.attr == 'func'
                )
                if is_sa_func:
                    violations.append(
                        Violation(
                            path=rel_path,
                            line=node.lineno,
                            rule='DIALECT_SQL_FUNC',
                            detail=f'dialect-specific SQLAlchemy `func.{node.func.attr}()` outside persistence layer',
                            guidance='use a dialect-agnostic query helper in langbot.pkg.persistence',
                        )
                    )
        elif (
            not storage_allowed
            and not rel_path.startswith(LIBS_PREFIX)
            and isinstance(node, ast.Constant)
            and isinstance(node.value, str)
        ):
            match = RAW_DIALECT_SQL_RE.search(node.value)
            if match:
                violations.append(
                    Violation(
                        path=rel_path,
                        line=node.lineno,
                        rule='RAW_DIALECT_SQL',
                        detail=f'dialect-specific SQL token `{match.group(0)}` outside persistence layer',
                        guidance='delegate schema/tenant/locking SQL to langbot.pkg.persistence',
                    )
                )

    if not storage_allowed:
        _EngineBypassVisitor(rel_path, violations).visit(tree)

    violations.sort(key=lambda item: (item.path, item.line, item.rule, item.detail))
    return violations


def scan_repo(root: Path) -> list[Violation]:
    src_root = root / 'src' / 'langbot'
    if not src_root.is_dir():
        raise FileNotFoundError(f'Source directory does not exist: {src_root}')
    violations: list[Violation] = []
    for path in sorted(src_root.rglob('*.py')):
        if path.is_symlink():
            continue
        rel_path = path.relative_to(root).as_posix()
        with tokenize.open(path) as handle:
            source = handle.read()
        violations.extend(scan_file(rel_path, source))
    return violations


def build_baseline(violations: list[Violation]) -> dict[str, dict[str, int]]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for item in violations:
        counts[item.path][item.rule] += 1
    return {path: dict(sorted(counter.items())) for path, counter in sorted(counts.items())}


def evaluate(
    violations: list[Violation],
    baseline: dict[str, dict[str, int]],
) -> tuple[list[Violation], list[str]]:
    by_key: dict[tuple[str, str], list[Violation]] = defaultdict(list)
    for item in violations:
        by_key[(item.path, item.rule)].append(item)

    failures: list[Violation] = []
    stale_notices: list[str] = []

    all_keys = sorted(set(by_key.keys()) | {(path, rule) for path, rules in baseline.items() for rule in rules})
    for path, rule in all_keys:
        found = by_key.get((path, rule), [])
        allowed = baseline.get(path, {}).get(rule, 0)
        if len(found) > allowed:
            failures.extend(found)
        elif len(found) < allowed:
            stale_notices.append(
                f'{path}: {rule} baseline allows {allowed} but only {len(found)} remain '
                '(run `python scripts/gates/check_storage_boundaries.py --update-baseline`)'
            )

    return failures, stale_notices


def _parse_baseline(raw: object, source_label: str) -> dict[str, dict[str, int]]:
    if not isinstance(raw, dict):
        raise ValueError(f'Baseline must be a JSON object: {source_label}')
    result: dict[str, dict[str, int]] = {}
    for file_path, rules in raw.items():
        if not isinstance(file_path, str) or not file_path or not isinstance(rules, dict) or not rules:
            raise ValueError(f'Invalid baseline entry for {file_path!r}')
        parsed_rules: dict[str, int] = {}
        for rule, count in rules.items():
            if (
                not isinstance(rule, str)
                or not rule
                or isinstance(count, bool)
                or not isinstance(count, int)
                or count <= 0
            ):
                raise ValueError(f'Invalid baseline count for {file_path}:{rule}')
            parsed_rules[rule] = count
        result[file_path] = parsed_rules
    return result


def load_baseline(path: Path) -> dict[str, dict[str, int]]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding='utf-8'))
    return _parse_baseline(raw, str(path))


def _load_json_from_git_ref(root: Path, git_ref: str, rel_path: str) -> object:
    proc = subprocess.run(
        ['git', '-C', str(root), 'show', f'{git_ref}:{rel_path}'],
        capture_output=True,
        text=True,
    )
    if proc.returncode and rel_path in {
        'scripts/gates/storage_boundaries_baseline.json',
        'scripts/gates/storage_boundaries_readiness.json',
    }:
        # Base refs can predate the relocation of the gate manifests.
        legacy_path = rel_path.replace('scripts/gates/', 'scripts/', 1)
        legacy = subprocess.run(
            ['git', '-C', str(root), 'show', f'{git_ref}:{legacy_path}'],
            capture_output=True,
            text=True,
        )
        if legacy.returncode == 0:
            proc = legacy
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f'exit code {proc.returncode}'
        raise ValueError(f'Failed to load {rel_path} from git ref {git_ref!r}: {detail}')
    return json.loads(proc.stdout)


def _repo_rel_or_default(root: Path, path: Path, default_rel: str) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return default_rel


def load_baseline_from_ref_or_path(root: Path, baseline_path: Path, base_spec: str) -> dict[str, dict[str, int]]:
    candidate = Path(base_spec)
    if candidate.is_file():
        return load_baseline(candidate)
    rel_path = _repo_rel_or_default(root, baseline_path, 'scripts/gates/storage_boundaries_baseline.json')
    raw = _load_json_from_git_ref(root, base_spec, rel_path)
    return _parse_baseline(raw, f'{base_spec}:{rel_path}')


def _parse_readiness(raw: object, source_label: str) -> dict[str, dict[str, dict]]:
    if not isinstance(raw, dict):
        raise ValueError(f'Readiness manifest must be a JSON object: {source_label}')
    return raw


def load_readiness(path: Path) -> dict[str, dict[str, dict]]:
    if not path.exists():
        raise FileNotFoundError(f'Storage boundaries readiness file does not exist: {path}')
    raw = json.loads(path.read_text(encoding='utf-8'))
    return _parse_readiness(raw, str(path))


def load_readiness_from_ref_or_path(root: Path, readiness_path: Path, base_spec: str) -> dict[str, dict[str, dict]]:
    candidate = Path(base_spec)
    if candidate.is_file():
        return load_readiness(candidate)
    rel_path = _repo_rel_or_default(root, readiness_path, 'scripts/gates/storage_boundaries_readiness.json')
    raw = _load_json_from_git_ref(root, base_spec, rel_path)
    return _parse_readiness(raw, f'{base_spec}:{rel_path}')


def expand_readiness_items(entry: dict) -> dict[str, dict]:
    items = entry.get('items')
    if isinstance(items, list):
        return {item['id']: item for item in items}
    return {entry['id']: entry}


def _validate_readiness_fields(
    entry: object,
    label: str,
    source_label: str,
    errors: list[str],
) -> tuple[str | None, str | None, str | None, bool | None]:
    if not isinstance(entry, dict):
        errors.append(f'{source_label}: INVALID_READINESS_ENTRY {label} must be a JSON object')
        return None, None, None, None

    item_id = entry.get('id')
    if not isinstance(item_id, str) or not item_id.strip():
        errors.append(f'{source_label}: INVALID_READINESS_ENTRY {label} `id` must be a non-empty string')
        item_id = None

    tier = entry.get('coverage_tier')
    if not isinstance(tier, str) or tier not in VALID_COVERAGE_TIERS:
        errors.append(
            f'{source_label}: INVALID_READINESS_ENTRY {label} has invalid `coverage_tier` {tier!r} '
            f'(expected one of {sorted(VALID_COVERAGE_TIERS)})'
        )
        tier = None

    mutation_status = entry.get('mutation_status')
    if not isinstance(mutation_status, str) or mutation_status not in VALID_MUTATION_STATUSES:
        errors.append(
            f'{source_label}: INVALID_READINESS_ENTRY {label} has invalid `mutation_status` {mutation_status!r} '
            f'(expected one of {sorted(VALID_MUTATION_STATUSES)})'
        )
        mutation_status = None

    admitted = entry.get('refactor_admitted')
    if not isinstance(admitted, bool):
        errors.append(f'{source_label}: INVALID_READINESS_ENTRY {label} `refactor_admitted` must be a boolean')
        admitted = None
    elif admitted and not (tier == 'sufficient' and mutation_status == 'verified'):
        errors.append(
            f'{source_label}: INVALID_REFACTOR_ADMISSION {label} sets `refactor_admitted=true` with '
            f'coverage_tier={tier!r}, mutation_status={mutation_status!r} '
            '(requires coverage_tier="sufficient" and mutation_status="verified")'
        )

    tests = entry.get('tests')
    if not isinstance(tests, list) or not all(isinstance(t, str) and t.strip() for t in tests):
        errors.append(f'{source_label}: INVALID_READINESS_ENTRY {label} `tests` must be a list of non-empty strings')

    notes = entry.get('notes')
    if not isinstance(notes, str):
        errors.append(f'{source_label}: INVALID_READINESS_ENTRY {label} `notes` must be a string')

    return item_id, tier, mutation_status, admitted


def validate_readiness(
    baseline: dict[str, dict[str, int]],
    readiness: dict[str, dict[str, dict]],
    *,
    source_label: str = 'scripts/gates/storage_boundaries_readiness.json',
) -> list[str]:
    errors: list[str] = []
    if not isinstance(readiness, dict):
        return [f'{source_label}: INVALID_READINESS_ENTRY readiness manifest must be a JSON object']

    baseline_keys = {(path, rule) for path, rules in baseline.items() for rule in rules}
    readiness_keys: set[tuple[str, str]] = set()

    for file_path, rules in sorted(readiness.items()):
        if not isinstance(file_path, str) or not file_path or not isinstance(rules, dict) or not rules:
            errors.append(
                f'{source_label}: INVALID_READINESS_ENTRY file entry {file_path!r} must map to a non-empty rule object'
            )
            continue
        for rule in sorted(rules.keys()):
            if not isinstance(rule, str) or not rule:
                errors.append(f'{source_label}: INVALID_READINESS_ENTRY invalid rule key {rule!r} under {file_path}')
                continue
            readiness_keys.add((file_path, rule))

    for file_path, rule in sorted(baseline_keys - readiness_keys):
        errors.append(
            f'{source_label}: MISSING_READINESS_ENTRY {file_path}:{rule} is present in baseline '
            'but missing in storage_boundaries_readiness.json'
        )

    for file_path, rule in sorted(readiness_keys - baseline_keys):
        errors.append(
            f'{source_label}: ORPHAN_READINESS_ENTRY {file_path}:{rule} is not present in '
            'storage_boundaries_baseline.json'
        )

    seen_item_ids: dict[str, str] = {}
    for file_path, rule in sorted(baseline_keys & readiness_keys):
        expected_count = baseline[file_path][rule]
        entry = readiness[file_path][rule]
        label = f'{file_path}:{rule}'
        entry_id, tier, mutation_status, admitted = _validate_readiness_fields(entry, label, source_label, errors)
        if not isinstance(entry, dict):
            continue

        count = entry.get('count')
        if isinstance(count, bool) or not isinstance(count, int) or count != expected_count:
            errors.append(
                f'{source_label}: INVALID_READINESS_ENTRY {label} `count` is {count!r} '
                f'but baseline expects {expected_count}'
            )

        raw_items = entry.get('items')
        if expected_count > 1 and raw_items is None:
            errors.append(
                f'{source_label}: INVALID_READINESS_ENTRY {label} has count={expected_count} (>1) '
                'and must provide per-violation `items` entries'
            )
            continue

        if raw_items is None:
            if entry_id is not None:
                if entry_id in seen_item_ids:
                    errors.append(
                        f'{source_label}: DUPLICATE_READINESS_ID {entry_id!r} appears in both '
                        f'{seen_item_ids[entry_id]} and {label}'
                    )
                else:
                    seen_item_ids[entry_id] = label
            continue

        if not isinstance(raw_items, list) or len(raw_items) != expected_count:
            errors.append(
                f'{source_label}: INVALID_READINESS_ENTRY {label} `items` must be a list of length {expected_count}'
            )
            continue

        item_ids: list[str] = []
        item_tiers: list[str] = []
        item_mutations: list[str] = []
        item_admitted: list[bool] = []
        for idx, sub in enumerate(raw_items):
            sub_label = f'{label}[{idx}]'
            sub_id, sub_tier, sub_mut, sub_adm = _validate_readiness_fields(sub, sub_label, source_label, errors)
            if sub_id is not None:
                if sub_id in seen_item_ids:
                    errors.append(
                        f'{source_label}: DUPLICATE_READINESS_ID {sub_id!r} appears in both '
                        f'{seen_item_ids[sub_id]} and {sub_label}'
                    )
                else:
                    seen_item_ids[sub_id] = sub_label
                item_ids.append(sub_id)
            if sub_tier is not None:
                item_tiers.append(sub_tier)
            if sub_mut is not None:
                item_mutations.append(sub_mut)
            if sub_adm is not None:
                item_admitted.append(sub_adm)

        if len(item_ids) == expected_count and entry_id is not None:
            expected_parent_id = ','.join(item_ids)
            if entry_id != expected_parent_id:
                errors.append(
                    f'{source_label}: INVALID_READINESS_ENTRY {label} parent `id` is {entry_id!r} '
                    f'but items specify {expected_parent_id!r}'
                )

        if len(item_tiers) == expected_count and tier is not None:
            expected_tier = min(item_tiers, key=lambda t: TIER_RANK[t])
            if tier != expected_tier:
                errors.append(
                    f'{source_label}: INVALID_READINESS_ENTRY {label} parent `coverage_tier` is {tier!r} '
                    f'but conservative rollup of items requires {expected_tier!r}'
                )

        if len(item_mutations) == expected_count and mutation_status is not None:
            expected_mut = min(item_mutations, key=lambda m: MUTATION_RANK[m])
            if mutation_status != expected_mut:
                errors.append(
                    f'{source_label}: INVALID_READINESS_ENTRY {label} parent `mutation_status` is '
                    f'{mutation_status!r} but conservative rollup of items requires {expected_mut!r}'
                )

        if len(item_admitted) == expected_count and admitted is not None:
            expected_admitted = all(item_admitted)
            if admitted != expected_admitted:
                errors.append(
                    f'{source_label}: INVALID_READINESS_ENTRY {label} parent `refactor_admitted` is '
                    f'{admitted} but item-level rollup requires {expected_admitted}'
                )

    return sorted(errors)


def check_refactor_admission(
    base_baseline: dict[str, dict[str, int]],
    base_readiness: dict[str, dict[str, dict]],
    target_baseline: dict[str, dict[str, int]],
    target_readiness: dict[str, dict[str, dict]],
) -> list[str]:
    errors: list[str] = []
    errors.extend(
        validate_readiness(
            base_baseline,
            base_readiness,
            source_label='base:scripts/gates/storage_boundaries_readiness.json',
        )
    )
    errors.extend(
        validate_readiness(
            target_baseline,
            target_readiness,
            source_label='target:scripts/gates/storage_boundaries_readiness.json',
        )
    )
    if errors:
        return errors

    for file_path, rules in sorted(base_baseline.items()):
        for rule, base_count in sorted(rules.items()):
            target_count = target_baseline.get(file_path, {}).get(rule, 0)
            if target_count >= base_count:
                continue

            base_items = expand_readiness_items(base_readiness[file_path][rule])
            target_items = expand_readiness_items(target_readiness[file_path][rule]) if target_count > 0 else {}

            unexpected = sorted(set(target_items.keys()) - set(base_items.keys()))
            if unexpected:
                errors.append(
                    f'scripts/gates/storage_boundaries_readiness.json: UNKNOWN_REMAINING_ITEM_ID '
                    f'{file_path}:{rule} target contains item IDs not in base: {unexpected}'
                )
                continue

            removed_ids = sorted(set(base_items.keys()) - set(target_items.keys()))
            for item_id in removed_ids:
                item = base_items[item_id]
                if not (
                    item['refactor_admitted'] is True
                    and item['coverage_tier'] == 'sufficient'
                    and item['mutation_status'] == 'verified'
                ):
                    errors.append(
                        f'scripts/gates/storage_boundaries_baseline.json: UNADMITTED_REFACTOR '
                        f'{item_id} ({file_path}:{rule}) reduced/removed without base admission '
                        f'(coverage_tier={item["coverage_tier"]!r}, '
                        f'mutation_status={item["mutation_status"]!r}, '
                        f'refactor_admitted={item["refactor_admitted"]})'
                    )

    return sorted(errors)


def summarize_readiness(readiness: dict[str, dict[str, dict]]) -> dict:
    by_tier = {tier: 0 for tier in sorted(VALID_COVERAGE_TIERS)}
    by_mutation = {status: 0 for status in sorted(VALID_MUTATION_STATUSES)}
    admitted = 0
    total = 0
    for file_path, rules in sorted(readiness.items()):
        if not isinstance(rules, dict):
            continue
        for rule, entry in sorted(rules.items()):
            if not isinstance(entry, dict):
                continue
            items = entry.get('items') if isinstance(entry.get('items'), list) else [entry]
            for item in items:
                if not isinstance(item, dict):
                    continue
                total += 1
                tier = item.get('coverage_tier')
                if tier in by_tier:
                    by_tier[tier] += 1
                status = item.get('mutation_status')
                if status in by_mutation:
                    by_mutation[status] += 1
                if item.get('refactor_admitted') is True:
                    admitted += 1
    return {
        'total': total,
        'by_coverage_tier': by_tier,
        'by_mutation_status': by_mutation,
        'refactor_admitted': admitted,
    }


def _resolve_readiness_path(baseline_path: Path, readiness_arg: Path | None) -> Path | None:
    if readiness_arg is not None:
        return readiness_arg
    if baseline_path.resolve() == DEFAULT_BASELINE.resolve():
        return DEFAULT_READINESS
    sibling = baseline_path.with_name('storage_boundaries_readiness.json')
    return sibling if sibling.exists() else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT, help='Repository root directory')
    parser.add_argument(
        '--baseline',
        type=Path,
        default=DEFAULT_BASELINE,
        help='Path to ratchet baseline JSON file',
    )
    parser.add_argument(
        '--readiness',
        type=Path,
        default=None,
        help='Path to storage boundaries readiness JSON file (defaults to sibling manifest for default baseline)',
    )
    parser.add_argument(
        '--strict-baseline',
        action='store_true',
        help='Also fail when existing baseline entries exceed actual violation counts',
    )
    parser.add_argument(
        '--update-baseline',
        action='store_true',
        help='Write the current violation counts to the baseline file and exit 0',
    )
    parser.add_argument(
        '--check-refactor-admission',
        metavar='BASE_REF_OR_BASELINE_JSON',
        default=None,
        help=(
            'Verify that any baseline count decrease relative to BASE_REF_OR_BASELINE_JSON '
            'only removes items with refactor_admitted=true in base readiness'
        ),
    )
    parser.add_argument(
        '--base-readiness',
        type=Path,
        default=None,
        help='Explicit base readiness JSON path when --check-refactor-admission points to a baseline JSON file',
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()

    if args.check_refactor_admission is not None:
        try:
            target_baseline = load_baseline(args.baseline)
            target_readiness_path = (
                args.readiness
                if args.readiness is not None
                else (
                    DEFAULT_READINESS
                    if args.baseline.resolve() == DEFAULT_BASELINE.resolve()
                    else args.baseline.with_name('storage_boundaries_readiness.json')
                )
            )
            target_readiness = load_readiness(target_readiness_path)
            base_baseline = load_baseline_from_ref_or_path(root, args.baseline, args.check_refactor_admission)
            if args.base_readiness is not None:
                base_readiness = load_readiness(args.base_readiness)
            elif Path(args.check_refactor_admission).is_file():
                base_readiness = load_readiness(
                    Path(args.check_refactor_admission).with_name('storage_boundaries_readiness.json')
                )
            else:
                base_readiness = load_readiness_from_ref_or_path(
                    root, target_readiness_path, args.check_refactor_admission
                )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f'ERROR: {exc}', file=sys.stderr)
            return 2

        admission_errors = check_refactor_admission(base_baseline, base_readiness, target_baseline, target_readiness)
        if admission_errors:
            print('Storage boundary refactor admission violations detected:')
            for err in admission_errors:
                print('  ' + err)
            return 1
        return 0

    try:
        violations = scan_repo(root)
    except FileNotFoundError as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2

    if args.update_baseline:
        data = build_baseline(violations)
        args.baseline.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        print(f'Updated baseline at {args.baseline} ({len(violations)} tracked legacy violations).')
        return 0

    try:
        baseline = load_baseline(args.baseline)
    except (ValueError, json.JSONDecodeError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2

    readiness_path = _resolve_readiness_path(args.baseline, args.readiness)
    if readiness_path is not None:
        try:
            readiness = load_readiness(readiness_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f'ERROR: {exc}', file=sys.stderr)
            return 2
        readiness_errors = validate_readiness(baseline, readiness, source_label=str(readiness_path))
        if readiness_errors:
            print('Storage boundary readiness violations detected:')
            for err in readiness_errors:
                print('  ' + err)
            return 1

    failures, stale_notices = evaluate(violations, baseline)

    if failures:
        print('Storage / layer boundary violations detected (exceeds ratchet baseline):')
        for item in failures:
            print('  ' + item.format())
        return 1

    if stale_notices:
        prefix = 'ERROR (strict baseline)' if args.strict_baseline else 'INFO (baseline can be tightened)'
        for notice in stale_notices:
            print(f'{prefix}: {notice}')
        if args.strict_baseline:
            return 1

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
