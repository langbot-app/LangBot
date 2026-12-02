#!/usr/bin/env python3
"""A deterministic OpenAI Chat Completions server for local regression tests."""

import argparse
import json
from pathlib import Path
import sys

if __package__:
    from tools.regression.mock_llm_server import MockServer, validate_scenarios
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from regression.mock_llm_server import MockServer, validate_scenarios


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=18080)
    parser.add_argument(
        '--scenarios',
        type=Path,
        default=Path(__file__).resolve().parents[1] / 'fixtures' / 'mock_llm_scenarios.json',
    )
    parser.add_argument(
        '--record',
        type=Path,
        help='Append request/response JSONL without HTTP headers; use test data only',
    )
    args = parser.parse_args()
    scenarios = json.loads(args.scenarios.read_text(encoding='utf-8'))
    try:
        validate_scenarios(scenarios)
    except ValueError as exc:
        parser.error(str(exc))
    with MockServer((args.host, args.port), scenarios, args.record) as server:
        print(f'Mock LLM: http://{args.host}:{server.server_port}/v1', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
