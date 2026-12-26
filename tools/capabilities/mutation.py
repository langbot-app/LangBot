"""Standalone AST mutation-testing engine running in isolated directory overlays.

Never modifies the repository working tree: each mutant executes inside a
temporary overlay that symlinks sibling packages and replaces only the target
module on PYTHONPATH.
"""

from __future__ import annotations

import ast
from collections import Counter
import concurrent.futures
import copy
from dataclasses import asdict, dataclass
import difflib
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from xml.etree import ElementTree


CMP_MUTATIONS: dict[type[ast.cmpop], tuple[type[ast.cmpop], ...]] = {
    ast.Eq: (ast.NotEq,),
    ast.NotEq: (ast.Eq,),
    ast.Lt: (ast.LtE, ast.GtE),
    ast.LtE: (ast.Lt, ast.Gt),
    ast.Gt: (ast.GtE, ast.LtE),
    ast.GtE: (ast.Gt, ast.Lt),
    ast.In: (ast.NotIn,),
    ast.NotIn: (ast.In,),
    ast.Is: (ast.IsNot,),
    ast.IsNot: (ast.Is,),
}

BOOL_MUTATIONS: dict[type[ast.boolop], type[ast.boolop]] = {
    ast.And: ast.Or,
    ast.Or: ast.And,
}

BIN_MUTATIONS: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
}

OPERATOR_GROUPS = frozenset({'cmp', 'bool', 'bin', 'const', 'int', 'if'})


@dataclass(frozen=True)
class Mutant:
    id: str
    line: int
    operator: str
    diff: str
    source: str


@dataclass(frozen=True)
class MutantRun:
    id: str
    line: int
    operator: str
    status: str
    runs: list[str]
    elapsed_seconds: float
    diff: str
    tail: list[str]


def generate_mutants(
    source: str,
    *,
    operators: frozenset[str] | set[str] | None = None,
    max_mutants: int | None = None,
) -> list[Mutant]:
    """Generate deduplicated single-site AST mutants for Python source code."""
    enabled = OPERATOR_GROUPS if operators is None else frozenset(operators)
    unknown = enabled - OPERATOR_GROUPS
    if unknown:
        raise ValueError(f'Unknown mutation operators: {sorted(unknown)}; valid: {sorted(OPERATOR_GROUPS)}')
    if max_mutants is not None and max_mutants < 1:
        raise ValueError('max_mutants must be >= 1')

    tree = ast.parse(source)
    base_nodes = list(ast.walk(tree))
    base_unparsed = ast.unparse(tree)
    seen = {base_unparsed}
    mutants: list[Mutant] = []

    def emit(idx: int, op_label: str, apply_fn) -> None:
        if max_mutants is not None and len(mutants) >= max_mutants:
            return
        cloned = copy.deepcopy(tree)
        nodes = list(ast.walk(cloned))
        node = nodes[idx]
        line = getattr(node, 'lineno', 0)
        apply_fn(node)
        ast.fix_missing_locations(cloned)
        try:
            mutated = ast.unparse(cloned)
        except Exception:
            return
        if mutated in seen:
            return
        seen.add(mutated)
        diff = ''.join(
            difflib.unified_diff(
                base_unparsed.splitlines(keepends=True),
                mutated.splitlines(keepends=True),
                fromfile='orig',
                tofile='mut',
                n=1,
            )
        )
        mutants.append(
            Mutant(
                id=f'M{len(mutants) + 1:03d}',
                line=line,
                operator=op_label,
                diff=diff,
                source=mutated,
            )
        )

    for idx, node in enumerate(base_nodes):
        if max_mutants is not None and len(mutants) >= max_mutants:
            break
        if 'cmp' in enabled and isinstance(node, ast.Compare) and len(node.ops) == 1:
            op_cls = type(node.ops[0])
            for repl in CMP_MUTATIONS.get(op_cls, ()):
                emit(idx, f'cmp:{op_cls.__name__}->{repl.__name__}', lambda n, r=repl: n.ops.__setitem__(0, r()))
        elif 'bool' in enabled and isinstance(node, ast.BoolOp) and type(node.op) in BOOL_MUTATIONS:
            op_cls = type(node.op)
            repl = BOOL_MUTATIONS[op_cls]
            emit(idx, f'bool:{op_cls.__name__}->{repl.__name__}', lambda n, r=repl: setattr(n, 'op', r()))
        elif 'bin' in enabled and isinstance(node, ast.BinOp) and type(node.op) in BIN_MUTATIONS:
            op_cls = type(node.op)
            repl = BIN_MUTATIONS[op_cls]
            emit(idx, f'bin:{op_cls.__name__}->{repl.__name__}', lambda n, r=repl: setattr(n, 'op', r()))
        elif 'const' in enabled and isinstance(node, ast.Constant) and isinstance(node.value, bool):
            emit(idx, f'const:{node.value}->{not node.value}', lambda n: setattr(n, 'value', not n.value))
        elif (
            'int' in enabled
            and isinstance(node, ast.Constant)
            and isinstance(node.value, int)
            and not isinstance(node.value, bool)
        ):
            for delta in (-1, 1):
                new_value = node.value + delta
                emit(idx, f'int:{node.value}->{new_value}', lambda n, v=new_value: setattr(n, 'value', v))
        elif 'if' in enabled and isinstance(node, ast.If):
            emit(idx, 'if:negate', lambda n: setattr(n, 'test', ast.UnaryOp(op=ast.Not(), operand=n.test)))

    return mutants


def _build_overlay(repo_root: Path, target_rel: Path, overlay: Path, replacement_source: str | None) -> None:
    """Create a lightweight overlay tree shadowing only target_rel."""
    parts = target_rel.parts
    src_cur = repo_root
    dst_cur = overlay
    for idx, part in enumerate(parts):
        is_last = idx == len(parts) - 1
        for entry in src_cur.iterdir():
            if entry.name == '__pycache__':
                continue
            dst_entry = dst_cur / entry.name
            if entry.name == part:
                if is_last:
                    content = (
                        replacement_source if replacement_source is not None else entry.read_text(encoding='utf-8')
                    )
                    dst_entry.write_text(content, encoding='utf-8')
                else:
                    dst_entry.mkdir()
            else:
                os.symlink(entry, dst_entry)
        if not is_last:
            src_cur = src_cur / part
            dst_cur = dst_cur / part


def _resolve_command(command: list[str], python_executable: str) -> list[str]:
    if not command:
        raise ValueError('test command must not be empty')
    head = command[0]
    if head in {'python', 'python3'}:
        return [python_executable, *command[1:]]
    if head == 'pytest':
        return [python_executable, '-m', 'pytest', *command[1:]]
    return list(command)


def _is_pytest(argv):
    return Path(argv[0]).name == 'pytest' or argv[1:3] == ['-m', 'pytest']


def _pytest_status(directory, target, digest, code):
    """An unloaded target, missing results, setup failure or skip is inconclusive."""
    try:
        metadata = json.loads((directory / 'loaded.json').read_text(encoding='utf-8'))
        cases = list(ElementTree.parse(directory / 'pytest.xml').iter('testcase'))
        if (
            not metadata['modules']
            or metadata['sha256'] != digest
            or metadata['source'] != str(target)
            or not metadata['tests']
            or not metadata['executed']
            or (code == 0 and set(metadata['executed']) != set(metadata['tests']))
            or metadata['incomplete']
            or not cases
            or any(t.find('skipped') is not None or t.find('error') is not None for t in cases)
        ):
            return 'INCOMPLETE'
    except (OSError, ValueError, ElementTree.ParseError, KeyError):
        return 'INCOMPLETE'
    failures = [failure.get('message', '') for case in cases for failure in case.findall('failure')]
    if not failures and code == 0:
        return 'SURVIVED'
    if failures and code == 1:
        if all(msg.startswith(('AssertionError:', 'assert ')) for msg in failures):
            return 'KILLED'
        return 'TEST_FAILURE'
    return 'INCOMPLETE'


def _execute_in_overlay(
    repo_root: Path,
    target_rel: Path,
    command: list[str],
    *,
    replacement_source: str | None,
    timeout_seconds: float,
    python_executable: str,
    evidence: Path | None = None,
) -> tuple[str, float, list[str]]:
    started = time.monotonic()
    argv = _resolve_command(list(command), python_executable)
    with tempfile.TemporaryDirectory(prefix='langbot-mut-') as temp_dir:
        overlay = Path(temp_dir).resolve()
        _build_overlay(repo_root, target_rel, overlay, replacement_source)
        env = dict(os.environ)
        existing_pythonpath = env.get('PYTHONPATH', '')
        overlay_paths = [str(overlay)]
        if target_rel.parts and target_rel.parts[0] == 'src':
            overlay_paths.insert(0, str(overlay / 'src'))
        overlay_paths.append(str(repo_root))
        if existing_pythonpath:
            overlay_paths.append(existing_pythonpath)
        # Keep old receipts out of the decision even when the output path is reused.
        artifacts = Path(tempfile.mkdtemp(dir=overlay))
        target = overlay / target_rel
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        pytest_run = _is_pytest(argv)
        if pytest_run:
            overlay_paths.append(str(Path(__file__).resolve().parents[2]))
            env.update(LANGBOT_MUTATION_TARGET=str(target), LANGBOT_MUTATION_RECEIPT=str(artifacts / 'loaded.json'))
            argv.extend(['-p', 'tools.capabilities.mutation_probe', f'--junitxml={artifacts / "pytest.xml"}'])
        env['PYTHONPATH'] = os.pathsep.join(overlay_paths)
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        try:
            proc = subprocess.run(
                argv,
                cwd=str(overlay),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
            elapsed = round(time.monotonic() - started, 2)
            tail = (proc.stdout + '\n' + proc.stderr).strip().splitlines()[-4:]
            if evidence:
                (artifacts / 'test.log').write_text(proc.stdout + '\n' + proc.stderr, encoding='utf-8')
            if pytest_run and proc.returncode in (0, 1):
                return _pytest_status(artifacts, target, digest, proc.returncode), elapsed, tail
            if proc.returncode == 0:
                return 'SURVIVED', elapsed, tail
            if proc.returncode == 1:
                return 'KILLED', elapsed, tail
            return f'ERROR({proc.returncode})', elapsed, tail
        except subprocess.TimeoutExpired as exc:
            if evidence:
                (artifacts / 'test.log').write_bytes((exc.stdout or b'') + b'\n' + (exc.stderr or b''))
            return 'TIMEOUT', round(timeout_seconds, 2), [f'timeout after {timeout_seconds}s']
        finally:
            if evidence:
                shutil.copytree(artifacts, evidence, dirs_exist_ok=True)


def _aggregate_status(statuses: list[str]) -> str:
    unique = set(statuses)
    if len(unique) == 1:
        return statuses[0]
    return 'FLAKY'


def format_markdown_report(report: dict) -> str:
    summary = report['summary']
    lines = [
        f'# Mutation Audit: `{report["target"]}`',
        '',
        f'- **Command**: `{report["test_command"]}`',
        f'- **Evidence**: {report.get("evidence_basis", "generation only")} (exploratory)',
        f'- **Mutants generated**: {report["total_generated"]} (executed: {report["total_executed"]})',
        f'- **Repeats per mutant**: {report["repeats"]} | **Workers**: {report["workers"]} | **Timeout**: {report["timeout_seconds"]}s',
        f'- **Baseline**: `{report["baseline"]["status"]}` ({report["baseline"]["elapsed_seconds"]}s)',
        f'- **Wall time**: {report["elapsed_seconds"]}s',
        '',
        '## Outcome Summary',
        '',
        '| Status | Count |',
        '| --- | ---: |',
    ]
    for status in ('KILLED', 'SURVIVED', 'TIMEOUT', 'FLAKY'):
        if status in summary:
            lines.append(f'| `{status}` | {summary[status]} |')
    for status, count in sorted(summary.items()):
        if status not in {'KILLED', 'SURVIVED', 'TIMEOUT', 'FLAKY'}:
            lines.append(f'| `{status}` | {count} |')

    non_killed = [row for row in report['mutants'] if row['status'] != 'KILLED']
    lines.extend(['', '## Non-Killed Mutants', ''])
    if report['dry_run']:
        lines.append('Dry run. No mutation was executed.')
    elif not report['total_executed']:
        lines.append('No mutation was executed.')
    elif not non_killed:
        lines.append('All executed mutants were killed.')
    else:
        for row in non_killed:
            lines.append(f'### `{row["id"]}` (L{row["line"]} `{row["operator"]}` — `{row["status"]}`)')
            lines.append('')
            lines.append('```diff')
            diff_lines = [
                dl for dl in row['diff'].splitlines() if dl.startswith(('-', '+')) and not dl.startswith(('---', '+++'))
            ]
            lines.extend(diff_lines or ['(empty diff)'])
            lines.append('```')
            lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


def run_mutation_audit(
    repo_root: Path,
    target: Path,
    test_command: str | list[str],
    *,
    operators: frozenset[str] | set[str] | None = None,
    only_ids: set[str] | None = None,
    max_mutants: int | None = None,
    workers: int = 4,
    timeout_seconds: float = 20.0,
    repeats: int = 1,
    dry_run: bool = False,
    output_dir: Path | None = None,
    python_executable: str | None = None,
) -> dict:
    """Generate and optionally execute isolated AST mutants against a test command."""
    repo_root = repo_root.resolve()
    target_abs = (repo_root / target).resolve() if not target.is_absolute() else target.resolve()
    if not target_abs.is_file():
        raise FileNotFoundError(f'Target module not found: {target}')
    try:
        target_rel = target_abs.relative_to(repo_root)
    except ValueError as exc:
        raise ValueError(f'Target must be inside repository root {repo_root}: {target_abs}') from exc

    if workers < 1:
        raise ValueError('workers must be >= 1')
    if timeout_seconds <= 0:
        raise ValueError('timeout_seconds must be > 0')
    if repeats < 1:
        raise ValueError('repeats must be >= 1')

    argv = shlex.split(test_command) if isinstance(test_command, str) else list(test_command)
    cmd_str = shlex.join(argv)
    py = python_executable or sys.executable

    source = target_abs.read_text(encoding='utf-8')
    all_mutants = generate_mutants(source, operators=operators, max_mutants=max_mutants)
    if only_ids is not None:
        missing = only_ids - {m.id for m in all_mutants}
        if missing:
            raise ValueError(f'Unknown mutation IDs in this selection: {sorted(missing)}')
    selected = [m for m in all_mutants if only_ids is None or m.id in only_ids]
    if not selected:
        raise ValueError('No mutants selected. Check the target, operators and IDs.')

    started = time.monotonic()
    if dry_run:
        report = {
            'target': target_rel.as_posix(),
            'test_command': cmd_str,
            'dry_run': True,
            'total_generated': len(all_mutants),
            'total_executed': 0,
            'workers': workers,
            'timeout_seconds': timeout_seconds,
            'repeats': repeats,
            'baseline': {'status': 'SKIPPED', 'elapsed_seconds': 0.0, 'tail': []},
            'summary': {},
            'elapsed_seconds': round(time.monotonic() - started, 2),
            'mutants': [
                {'id': m.id, 'line': m.line, 'operator': m.operator, 'status': 'PENDING', 'runs': [], 'diff': m.diff}
                for m in selected
            ],
        }
        _write_outputs(output_dir, report)
        return report

    base_status, base_elapsed, base_tail = _execute_in_overlay(
        repo_root,
        target_rel,
        argv,
        replacement_source=None,
        timeout_seconds=timeout_seconds,
        python_executable=py,
        evidence=output_dir / 'runs' / 'baseline' if output_dir else None,
    )
    if base_status != 'SURVIVED':
        raise RuntimeError(f'Baseline test command failed ({base_status}): {" | ".join(base_tail)}')

    def eval_mutant(mutant: Mutant) -> MutantRun:
        runs: list[str] = []
        total_t = 0.0
        last_tail: list[str] = []
        for attempt in range(repeats):
            st, dt, tail = _execute_in_overlay(
                repo_root,
                target_rel,
                argv,
                replacement_source=mutant.source,
                timeout_seconds=timeout_seconds,
                python_executable=py,
                evidence=output_dir / 'runs' / mutant.id / str(attempt + 1) if output_dir else None,
            )
            runs.append(st)
            total_t += dt
            last_tail = tail
        return MutantRun(
            id=mutant.id,
            line=mutant.line,
            operator=mutant.operator,
            status=_aggregate_status(runs),
            runs=runs,
            elapsed_seconds=round(total_t, 2),
            diff=mutant.diff,
            tail=last_tail,
        )

    results: list[MutantRun] = []
    if workers == 1 or len(selected) <= 1:
        results = [eval_mutant(m) for m in selected]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(eval_mutant, selected))

    summary = dict(sorted(Counter(r.status for r in results).items()))
    report = {
        'target': target_rel.as_posix(),
        'evidence_basis': 'pytest-junit-and-import' if _is_pytest(_resolve_command(argv, py)) else 'command-exit-only',
        'test_command': cmd_str,
        'dry_run': False,
        'total_generated': len(all_mutants),
        'total_executed': len(results),
        'workers': workers,
        'timeout_seconds': timeout_seconds,
        'repeats': repeats,
        'baseline': {'status': 'PASSED', 'elapsed_seconds': base_elapsed, 'tail': base_tail},
        'summary': summary,
        'elapsed_seconds': round(time.monotonic() - started, 2),
        'mutants': [asdict(r) for r in results],
    }
    _write_outputs(output_dir, report)
    return report


def _write_outputs(output_dir: Path | None, report: dict) -> None:
    if output_dir is None:
        return
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / 'mutation-report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    (output_dir / 'mutation-report.md').write_text(format_markdown_report(report), encoding='utf-8')
