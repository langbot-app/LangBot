"""Unified machine-readable refactor readiness and admission gate.

Checks both architectural debt inventories against their readiness manifests:
1. Module dependency graph ``legacy_upward_depends_on`` / ``legacy_upward_readiness``
   (``scripts/gates/module_graph.json``).
2. Storage & layer boundary ratchet ``scripts/gates/storage_boundaries_baseline.json`` /
   ``scripts/gates/storage_boundaries_readiness.json``.

Modes:
- ``--summary``: validate both readiness manifests and print current readiness counts.
- ``--base-ref <git-ref>`` (optional ``--target-ref <git-ref>``): compare target state
  against ``<git-ref>`` and fail non-zero if any removed legacy upward edge or reduced
  storage boundary item did not have ``refactor_admitted=true`` on the base ref.
- File-based comparison (``--base-graph`` / ``--base-storage-baseline``): compare
  explicit JSON files without requiring git history.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_module_graph as module_graph_gate  # noqa: E402
import check_storage_boundaries as storage_gate  # noqa: E402


DEFAULT_ROOT = SCRIPTS_DIR.parents[1]


def _load_target_graph(root: Path, graph_path: Path, target_ref: str | None) -> dict:
    if target_ref is not None:
        return module_graph_gate.load_graph_from_ref_or_path(root, graph_path, target_ref)
    return module_graph_gate.load_graph(graph_path)


def _load_target_storage(
    root: Path,
    baseline_path: Path,
    readiness_path: Path,
    target_ref: str | None,
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, dict]]]:
    if target_ref is not None:
        return (
            storage_gate.load_baseline_from_ref_or_path(root, baseline_path, target_ref),
            storage_gate.load_readiness_from_ref_or_path(root, readiness_path, target_ref),
        )
    return storage_gate.load_baseline(baseline_path), storage_gate.load_readiness(readiness_path)


def _emit_result(
    *,
    as_json: bool,
    payload: dict,
    text_lines: list[str],
    exit_code: int,
) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for line in text_lines:
            print(line)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT, help='Repository root directory')
    parser.add_argument('--summary', action='store_true', help='Validate manifests and print readiness summary')
    parser.add_argument('--json', dest='as_json', action='store_true', help='Emit machine-readable JSON output')

    parser.add_argument(
        '--base-ref',
        default=None,
        help='Git ref (e.g. origin/master) to load base module graph and storage boundary manifests from',
    )
    parser.add_argument(
        '--target-ref',
        default=None,
        help='Optional git ref to load target manifests from (defaults to working tree under --root)',
    )

    parser.add_argument('--base-graph', type=Path, default=None, help='Base module_graph.json file path')
    parser.add_argument(
        '--target-graph',
        type=Path,
        default=module_graph_gate.DEFAULT_GRAPH,
        help='Target module_graph.json file path',
    )
    parser.add_argument(
        '--base-storage-baseline',
        type=Path,
        default=None,
        help='Base storage_boundaries_baseline.json file path',
    )
    parser.add_argument(
        '--base-storage-readiness',
        type=Path,
        default=None,
        help='Base storage_boundaries_readiness.json file path',
    )
    parser.add_argument(
        '--target-storage-baseline',
        type=Path,
        default=storage_gate.DEFAULT_BASELINE,
        help='Target storage_boundaries_baseline.json file path',
    )
    parser.add_argument(
        '--target-storage-readiness',
        type=Path,
        default=storage_gate.DEFAULT_READINESS,
        help='Target storage_boundaries_readiness.json file path',
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()

    if args.summary:
        try:
            graph = _load_target_graph(root, args.target_graph, args.target_ref)
            baseline, readiness = _load_target_storage(
                root,
                args.target_storage_baseline,
                args.target_storage_readiness,
                args.target_ref,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f'ERROR: {exc}', file=sys.stderr)
            return 2

        graph_errors = [item.format() for item in module_graph_gate.validate_readiness(graph)]
        storage_errors = storage_gate.validate_readiness(baseline, readiness)
        all_errors = graph_errors + storage_errors
        payload = {
            'ok': not all_errors,
            'module_graph': module_graph_gate.summarize_readiness(graph),
            'storage_boundaries': storage_gate.summarize_readiness(readiness),
            'errors': all_errors,
        }
        if all_errors:
            lines = ['Readiness manifest validation failed:'] + [f'  {err}' for err in all_errors]
            return _emit_result(as_json=args.as_json, payload=payload, text_lines=lines, exit_code=1)

        mg = payload['module_graph']
        sb = payload['storage_boundaries']
        lines = [
            (
                f'module_graph: {mg["total"]} edges '
                f'(sufficient={mg["by_coverage_tier"]["sufficient"]}, '
                f'partial={mg["by_coverage_tier"]["partial"]}, '
                f'none={mg["by_coverage_tier"]["none"]}; '
                f'admitted={mg["refactor_admitted"]})'
            ),
            (
                f'storage_boundaries: {sb["total"]} items '
                f'(sufficient={sb["by_coverage_tier"]["sufficient"]}, '
                f'partial={sb["by_coverage_tier"]["partial"]}, '
                f'none={sb["by_coverage_tier"]["none"]}; '
                f'admitted={sb["refactor_admitted"]})'
            ),
        ]
        return _emit_result(as_json=args.as_json, payload=payload, text_lines=lines, exit_code=0)

    check_graph = args.base_ref is not None or args.base_graph is not None
    check_storage = args.base_ref is not None or args.base_storage_baseline is not None
    if not check_graph and not check_storage:
        parser.error('specify --summary, --base-ref, --base-graph, or --base-storage-baseline')

    graph_errors: list[str] = []
    storage_errors: list[str] = []

    try:
        if check_graph:
            target_graph = _load_target_graph(root, args.target_graph, args.target_ref)
            if args.base_graph is not None:
                base_graph = module_graph_gate.load_graph(args.base_graph)
            else:
                assert args.base_ref is not None
                base_graph = module_graph_gate.load_graph_from_ref_or_path(root, args.target_graph, args.base_ref)
            graph_errors = [
                item.format() for item in module_graph_gate.check_refactor_admission(base_graph, target_graph)
            ]

        if check_storage:
            target_baseline, target_readiness = _load_target_storage(
                root,
                args.target_storage_baseline,
                args.target_storage_readiness,
                args.target_ref,
            )
            if args.base_storage_baseline is not None:
                base_baseline = storage_gate.load_baseline(args.base_storage_baseline)
                base_readiness_path = (
                    args.base_storage_readiness
                    if args.base_storage_readiness is not None
                    else args.base_storage_baseline.with_name('storage_boundaries_readiness.json')
                )
                base_readiness = storage_gate.load_readiness(base_readiness_path)
            else:
                assert args.base_ref is not None
                base_baseline = storage_gate.load_baseline_from_ref_or_path(
                    root, args.target_storage_baseline, args.base_ref
                )
                base_readiness = storage_gate.load_readiness_from_ref_or_path(
                    root, args.target_storage_readiness, args.base_ref
                )
            storage_errors = storage_gate.check_refactor_admission(
                base_baseline,
                base_readiness,
                target_baseline,
                target_readiness,
            )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2

    all_errors = graph_errors + storage_errors
    payload = {
        'ok': not all_errors,
        'checked_module_graph': check_graph,
        'checked_storage_boundaries': check_storage,
        'module_graph_errors': graph_errors,
        'storage_boundary_errors': storage_errors,
    }
    if all_errors:
        lines = ['Refactor admission check failed:'] + [f'  {err}' for err in all_errors]
        return _emit_result(as_json=args.as_json, payload=payload, text_lines=lines, exit_code=1)

    return _emit_result(
        as_json=args.as_json,
        payload=payload,
        text_lines=['Refactor admission check passed (no unadmitted debt removals).'],
        exit_code=0,
    )


if __name__ == '__main__':
    raise SystemExit(main())
