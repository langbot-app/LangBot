#!/usr/bin/env python3
"""Serve deterministic OpenAI-compatible chat and embeddings for local regression tests."""

import argparse
import json
import os
from pathlib import Path
import sys
import time

if __package__:
    from tools.base.fake_llm_control import DEFAULT_CONFIG, time_fields
    from tools.base.fake_llm import DEFAULT_SCENARIOS, MockServer
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from base.fake_llm_control import DEFAULT_CONFIG, time_fields
    from base.fake_llm import DEFAULT_SCENARIOS, MockServer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host')
    parser.add_argument('--port', type=int)
    parser.add_argument('--model', help='Advertised model name in fixture mode')
    parser.add_argument('--state-file', type=Path, help='Write startup URL and PID as JSON')
    parser.add_argument('--e2e-fixture', type=Path, help='Enable configurable chat using an ordered rule fixture')
    parser.add_argument('--scenarios', type=Path, default=DEFAULT_SCENARIOS, help='JSON model-to-scenario mapping')
    parser.add_argument(
        '--record',
        type=Path,
        help='Append request/response JSONL without HTTP headers; use test data only',
    )
    args = parser.parse_args()

    def read_json(path):
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            parser.error(f'{path}: {exc}')

    scenarios = read_json(args.scenarios)
    fixture = None
    config = {}
    state_file = args.state_file
    host = args.host
    port = args.port
    model = args.model
    if args.e2e_fixture:
        fixture = read_json(args.e2e_fixture)
        if not isinstance(fixture, dict) or not isinstance(fixture.get('rules'), list):
            parser.error('e2e fixture must contain an ordered rules array')
        env = {
            key.removeprefix('LANGBOT_FAKE_PROVIDER_'): value
            for key, value in os.environ.items()
            if key.startswith('LANGBOT_FAKE_PROVIDER_')
        }
        host = host or env.get('HOST')
        if port is None:
            try:
                port = int(env.get('PORT') or '0')
            except ValueError:
                parser.error('LANGBOT_FAKE_PROVIDER_PORT must be an integer')
        model = model or env.get('MODEL_NAME') or env.get('MODEL') or 'gpt-4o-mini'
        if not state_file and env.get('STATE_FILE'):
            state_file = Path(env['STATE_FILE'])
        config = {key: env[key.upper()] for key in DEFAULT_CONFIG if env.get(key.upper())}
    host = host or '127.0.0.1'
    port = 18080 if port is None else port
    if not 0 <= port <= 65535:
        parser.error('port must be in 0..65535')
    try:
        server = MockServer((host, port), scenarios, args.record, fixture=fixture, model=model, config=config)
    except ValueError as exc:
        parser.error(str(exc))
    except OSError as exc:
        parser.error(f'{type(exc).__name__}: {exc}')
    with server:
        url = f'http://{host}:{server.server_port}'
        if fixture is not None or state_file:
            state = {
                'status': 'ready',
                'pid': os.getpid(),
                'url': url,
                'base_url': url + '/v1',
                'model': model,
                'started_at': time_fields('started', time.time())['started_at'],
            }
            if state_file:
                state_file.parent.mkdir(parents=True, exist_ok=True)
                pending = state_file.with_name(f'.{state_file.name}.{os.getpid()}.tmp')
                pending.write_text(json.dumps(state, indent=2) + '\n', encoding='utf-8')
                pending.replace(state_file)
            print(json.dumps(state), flush=True)
        else:
            print(f'Mock LLM: {url}/v1', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
