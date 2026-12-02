#!/usr/bin/env python3
"""Report source coverage produced exclusively by the E2E Core process."""

import argparse
import json
from pathlib import Path
from tools.capabilities.e2e_coverage_report import ROOT, build_report, render_markdown


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--coverage-json', type=Path, nargs='+', required=True)
    parser.add_argument('--module-graph', type=Path, default=ROOT / 'scripts/gates/module_graph.json')
    parser.add_argument(
        '--storage-boundaries', type=Path, default=ROOT / 'scripts/gates/storage_boundaries_readiness.json'
    )
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    try:
        report = build_report(args.coverage_json, args.module_graph, args.storage_boundaries)
    except ValueError as exc:
        parser.error(str(exc))
    (args.output / 'e2e-coverage-report.json').write_text(json.dumps(report, indent=2) + '\n')
    (args.output / 'e2e-coverage-report.md').write_text(render_markdown(report))
    if report['errors']:
        parser.error('; '.join(report['errors']))
    print(json.dumps(report['core'], indent=2))


if __name__ == '__main__':
    main()
