"""Prepare exact-size, disjoint replay files from the pinned public WikiText shard."""

import argparse
from pathlib import Path
from tools.capabilities.vdb_upload import load_profile
from tools.capabilities.vdb_corpus import prepare


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--parquet', type=Path, required=True)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        prepare(args.parquet, load_profile(args.profile), args.output)
    except (ImportError, OSError, ValueError) as exc:
        parser.exit(1, f'Prepare public corpus: {exc}\n')


if __name__ == '__main__':
    main()
