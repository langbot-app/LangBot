"""Combine Core and external Runner branch coverage from the protocol suite."""

import argparse
from collections import Counter
import configparser
from fnmatch import fnmatchcase
from pathlib import Path
import json
import re

from coverage import Coverage, CoverageData

RUNNERS = (
    'acp-agent-runner',
    'claude-code-agent',
    'codex-agent',
    'coze-agent',
    'deerflow-agent',
    'dify-agent',
    'langflow-agent',
    'multica-agent',
    'n8n-agent',
    'weknora-agent',
)
ROOT = Path(__file__).resolve().parents[2]


def verify_worker_shards(directory, shards):
    config = configparser.ConfigParser(interpolation=None)
    config.read(directory / '.coveragerc')
    aliases = dict(config.items('paths')) if config.has_section('paths') else {}
    missing = set(RUNNERS) - aliases.keys()
    if missing:
        raise ValueError(f'Missing worker artifact mappings: {", ".join(sorted(missing))}')

    # The first path is the checkout; only the extracted artifact aliases identify workers.
    pending = {
        plugin: [
            path for path in paths.splitlines()[1:] if re.fullmatch(r'\*/artifacts/sha256/[0-9a-f]{64}/code', path)
        ]
        for plugin, paths in aliases.items()
    }
    for shard in shards:
        data = CoverageData(basename=shard)
        data.read()
        for filename in data.measured_files():
            for plugin, patterns in list(pending.items()):
                if any(fnmatchcase(filename, pattern + '/*') for pattern in patterns) and data.lines(filename):
                    del pending[plugin]
            if not pending:
                return
    raise ValueError(f'No executed lines from installed worker artifacts: {", ".join(sorted(pending))}')


def combine(directory, output, *, require_workers=False):
    # Directory discovery uses the output basename, which differs from the worker shard prefix.
    shards = sorted(str(path) for path in directory.glob('.coverage.*') if path.is_file())
    if not shards:
        raise ValueError(f'No parallel coverage data in {directory}')
    if require_workers:
        verify_worker_shards(directory, shards)
    output.with_suffix('.coverage').unlink(missing_ok=True)
    cov = Coverage(config_file=str(directory / '.coveragerc'), data_file=str(output.with_suffix('.coverage')))
    cov.combine(data_paths=shards, strict=True, keep=True)
    cov.save()
    cov.json_report(outfile=str(output))
    data = json.loads(output.read_text())
    if not data['meta']['branch_coverage'] or not data['totals']['covered_lines']:
        raise ValueError(f'Missing measured branch coverage in {directory}')
    return data


def percent(covered, total):
    return f'{100 * covered / total:.2f}%' if total else '—'


def row(name, files, counts):
    stmts = counts['num_statements']
    branches = counts['num_branches']
    return (
        f'| {name} | {files} | {stmts} | {counts["missing_lines"]} | {percent(counts["covered_lines"], stmts)} '
        f'| {branches} | {counts["num_partial_branches"]} | {percent(counts["covered_branches"], branches)} |'
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--coverage-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    core = combine(args.coverage_dir / 'core', args.output / 'core-coverage.json')['totals']
    data = combine(args.coverage_dir / 'runners', args.output / 'runner-coverage.json', require_workers=True)
    header = [
        '| Runner | Files | Stmts | Missed | Line % | Branches | Partial | Branch % |',
        '|---|---:|---:|---:|---:|---:|---:|---:|',
    ]
    lines = ['## External Runner coverage', '', *header]
    detail = []
    groups = {plugin: {} for plugin in RUNNERS}
    for filename, info in sorted(data['files'].items()):
        plugin, *parts = Path(filename).resolve().relative_to(ROOT / 'plugins/Runner').parts
        groups[plugin]['/'.join(parts)] = info['summary']
    for plugin, files in groups.items():
        totals = Counter()
        for counts in files.values():
            totals.update({key: value for key, value in counts.items() if isinstance(value, int)})
        if not totals['covered_lines']:
            raise ValueError(f'No executed lines mapped to {plugin}')
        lines.append(row(plugin, len(files), totals))
        detail.extend(['', f'### {plugin}', '', *header, *(row(name, 1, counts) for name, counts in files.items())])
    lines.append(row('Total', len(data['files']), data['totals']))
    lines.extend(
        [
            '',
            f'Core lines {percent(core["covered_lines"], core["num_statements"])}, '
            f'branches {percent(core["covered_branches"], core["num_branches"])}.',
            *detail,
        ]
    )
    (args.output / 'runner-coverage.md').write_text('\n'.join(lines) + '\n')


if __name__ == '__main__':
    main()
