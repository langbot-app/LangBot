"""Run opt-in public RAG experiments on a disposable Linux LangBot and Chroma."""

import argparse
from pathlib import Path
import signal
import subprocess
from tools.regression.ci_runner import ROOT
from tools.regression.vdb_benchmark_local import run


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument(
        '--output', type=Path, required=True, help='New directory for reports and disposable fixture state'
    )
    parser.add_argument('--plugins', type=Path, default=ROOT / 'plugins', help='Trusted local LangBot fixture sources')
    parser.add_argument('--plugin-wheelhouse', type=Path, required=True)
    parser.add_argument('--suite', choices=('rss', 'scifact'), required=True)
    parser.add_argument(
        '--asset-cache',
        type=Path,
        default=Path.home() / '.cache/langbot/public-rag',
        help='Fetch or reuse hash-pinned public assets here',
    )
    parser.add_argument('--measure-memory', action='store_true', help='Sample owned Core and Runtime memory')
    parser.add_argument('--memory-mapping-every', type=int, default=0)
    parser.add_argument('--core-memray', action='store_true', help='Separate diagnostic allocation run, not for timing')
    parser.add_argument(
        '--memray-site', type=Path, help='Optional isolated directory containing the official Memray wheel'
    )
    parser.add_argument('--repeats', type=int, default=1, help='Fresh local deployment per repetition')
    parser.add_argument('--trial-timeout', type=int, default=900, help='Workload deadline in seconds')
    args = parser.parse_args(argv)
    if not 1 <= args.repeats <= 10 or not 30 <= args.trial_timeout <= 7200:
        parser.error('repeats must be 1..10 and trial-timeout 30..7200 seconds')
    if not 0 <= args.memory_mapping_every <= 100:
        parser.error('memory-mapping-every must be 0..100')
    if args.memray_site and not args.core_memray:
        parser.error('--memray-site requires --core-memray')
    for name in ('profile', 'output', 'plugins', 'plugin_wheelhouse', 'asset_cache', 'memray_site'):
        value = getattr(args, name)
        if value is not None:
            setattr(args, name, value.resolve())

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        return 0 if run(args) else 1
    except KeyboardInterrupt:
        parser.exit(130, 'Public RAG benchmark interrupted. Do not treat partial evidence as a complete trial.\n')
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'Local VDB benchmark setup failed: {exc}\n')
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == '__main__':
    raise SystemExit(main())
