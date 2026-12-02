"""Repeat explicit Skill Artifact pytest scenarios; never count skips as acceptance."""

from __future__ import annotations
import argparse
from pathlib import Path
import sys

if __package__:
    from tools.runners.skill_artifact_soak_engine import _supervise, run_command
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from runners.skill_artifact_soak_engine import _supervise, run_command


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--duration', type=float, default=3600)
    parser.add_argument('--interval', type=float, default=5)
    parser.add_argument('--timeout', type=float, default=900, help='Maximum seconds per pytest round')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('nodes', nargs='+', help='Exact pytest paths or node IDs for the changed boundary')
    args = parser.parse_args(argv)
    return run_command(args, parser.error)


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--supervise':
        raise SystemExit(_supervise(sys.argv[2:]))
    raise SystemExit(main())
