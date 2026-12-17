"""Run socket-free Box lifecycle schedules. Stop on the first failing prefix."""

import argparse
import asyncio
import json

from tools.cases.box.lifecycle_scenarios import CASES, ReplayFailure, simulate


async def sweep(args):
    for seed in range(args.seed, args.seed + args.seeds):
        try:
            await simulate(seed, args.steps, scenario=args.scenario, script=args.script)
        except ReplayFailure as error:
            return {'ok': False, **error.report}
    return dict(ok=True, seed=args.seed, seeds=args.seeds, steps=args.steps)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', type=int, default=0, help='First seed (inclusive)')
    parser.add_argument('--seeds', type=int, default=1)
    parser.add_argument('--steps', type=int, default=40)
    parser.add_argument('--scenario', choices=CASES, help='Run a single scenario, including optional same-binding')
    parser.add_argument(
        '--script', type=lambda value: value.split(','), default=(), help='Checkpoint prefix for step one'
    )
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if min(args.steps, args.seeds) < 1:
        parser.error('steps and seeds must be positive')
    result = asyncio.run(sweep(args))
    print(json.dumps(result, indent=None if args.json else 2))
    return int(not result['ok'])


if __name__ == '__main__':
    raise SystemExit(main())
