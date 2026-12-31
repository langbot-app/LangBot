"""Measure assistant HTTP turns and Docker residency on the selected checkout.

Run with the checkout's installed Core/SDK and dev dependencies, from its root.
Each replica uses its own SQLite instance, loopback model, Box directory, and Docker label.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import platform
import socket
import subprocess
import threading
import time
import uuid

import httpx
import yaml

from tests.e2e.test_workflow_e2e import _bootstrap_workspace, _data
from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories
from tests.e2e.utils.process_manager import LangBotProcess, find_project_root


PROOF = 'lifecycle-benchmark-3378'
TTL = 600


@contextmanager
def model_fixture():
    waiting = threading.Event()
    release = threading.Event()

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            prompt = next(m['content'] for m in payload['messages'] if m['role'] == 'user')
            replies = [json.loads(m['content']) for m in payload['messages'] if m['role'] == 'tool']
            if not replies:
                cmd = (
                    f'printf {PROOF} > /workspace/proof; cat /workspace/proof'
                    if 'seed' in str(prompt)
                    else 'cat /workspace/proof'
                )
            elif 'hold-peer' in str(prompt) and len(replies) == 1:
                waiting.set()
                if not release.wait(60):
                    raise TimeoutError('peer turn did not finish')
                cmd = 'cat /workspace/proof'
            else:
                cmd = None

            if cmd:
                delta = {
                    'tool_calls': [
                        {
                            'index': 0,
                            'id': f'c{len(replies)}',
                            'type': 'function',
                            'function': {'name': 'exec', 'arguments': json.dumps({'command': cmd})},
                        }
                    ]
                }
                finish = 'tool_calls'
            else:
                correct = all(r.get('ok') and r.get('stdout', '').strip() == PROOF for r in replies)
                delta, finish = {'content': PROOF if correct else 'invalid sandbox result'}, 'stop'

            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            for data, reason in [({'role': 'assistant', **delta}, None), ({}, finish)]:
                chunk = {
                    'id': 'local',
                    'object': 'chat.completion.chunk',
                    'model': 'fixture',
                    'created': 1,
                    'choices': [{'index': 0, 'delta': data, 'finish_reason': reason}],
                }
                self.wfile.write(('data: ' + json.dumps(chunk) + '\n\n').encode())
            self.wfile.write(b'data: [DONE]\n\n')

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    listener = threading.Thread(target=server.serve_forever, daemon=True)
    listener.start()
    try:
        yield server.server_port, waiting, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        listener.join()


def sample_window(events, begin, end, observations):
    """Clip container start/die intervals to a measured phase, including any already-running container."""
    by_id = {}
    for event in events:
        lifetime = by_id.setdefault(event['id'], {})
        lifetime[event['Action']] = event['timeNano']
    seconds = 0
    starts = 0
    for lifetime in by_id.values():
        if 'start' not in lifetime:
            continue
        opened = lifetime['start']
        starts += begin <= opened < end
        seconds += max(0, min(end, lifetime.get('die', end)) - max(begin, opened)) / 1e9
    return {'begin_ns': begin, 'end_ns': end, 'seconds': seconds, 'starts': starts, 'request_ms': observations}


def replica(root, number, args):
    root.mkdir()
    tag = 'lbbench-' + uuid.uuid4().hex[:12]
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    config_path = create_minimal_config(root, port=port)
    create_test_directories(root)
    config = yaml.safe_load(config_path.read_text())
    config['api']['host'] = '127.0.0.1'
    config['box'].update(enabled=True, backend='docker')
    config['box']['local']['image'] = 'python:3.12-alpine'
    config_path.write_text(yaml.safe_dump(config))
    core = LangBotProcess(
        project_root=find_project_root(),
        work_dir=root,
        port=port,
        timeout=150,
        collect_coverage=False,
        env_overrides={
            'LANGBOT_BOX_INSTANCE_ID': tag,
            'LANGBOT_BOX_DATA_DIR': str(root / 'runtime'),
            'LITELLM_LOCAL_MODEL_COST_MAP': 'True',
            'API__HOST': '127.0.0.1',
        },
    )
    with ExitStack() as stack:
        event_log = stack.enter_context((root / 'events.jsonl').open('w'))
        since = str(int(time.time()) - 1)
        stream = subprocess.Popen(
            [
                'docker',
                'events',
                '--since',
                since,
                '--filter',
                'type=container',
                '--filter',
                f'label=langbot.box.instance_id={tag}',
                '--filter',
                'event=start',
                '--filter',
                'event=die',
                '--format',
                '{{json .}}',
            ],
            stdout=event_log,
        )

        def end_stream():
            stream.terminate()
            stream.wait(10)

        stack.callback(end_stream)
        model_port, waiting, release = stack.enter_context(model_fixture())
        stack.callback(core.stop)
        if not core.start():
            raise RuntimeError(f'Core failed to start; see {root}')
        client = stack.enter_context(httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=75, trust_env=False))
        auth = _bootstrap_workspace(client, f'bench{number}@example.test')
        client.headers.update(auth['owner_headers'])

        def post(path, data):
            return _data(client.post('/api/v1/' + path, json=data))

        def get(path):
            return _data(client.get('/api/v1/' + path))

        status = get('assistant/sandbox')
        assert status['state'] == 'ready' and status.get('supports_turn_release', False) == (args.policy == 'early')
        provider = post(
            'provider/providers',
            {
                'name': 'benchmark',
                'requester': 'openai-chat-completions',
                'base_url': f'http://127.0.0.1:{model_port}/v1',
                'api_keys': ['fixture'],
            },
        )['uuid']
        model_data = {
            'name': 'gpt-4o',
            'provider_uuid': provider,
            'extra_args': {'request_policy': {'retries': 0}},
        }
        if args.policy == 'ttl':
            # The pinned pre-#4170 baseline still requires the legacy flag for assistant turns.
            model_data['abilities'] = ['func_call']
        model = post('provider/models/llm', model_data)['uuid']

        def capacity():
            return get('box/status')['capacity']['used']

        def turn(prompt):
            cid = post('assistant/conversations', {})['uuid']
            before = time.monotonic_ns()
            result = post(f'assistant/conversations/{cid}/turn', {'revision': 0, 'text': prompt, 'model_uuid': model})
            ms = (time.monotonic_ns() - before) / 1e6
            assert result['status'] == 'ready' and result['messages'][-1]['content'] == PROOF, result
            with (root / 'requests.jsonl').open('a') as trace:
                trace.write(json.dumps({'prompt': prompt, 'elapsed_ms': ms, 'correct': True}) + '\n')
            return ms

        active_after = int(args.policy == 'ttl')
        samples = []
        begin = time.time_ns()
        for idx in range(args.short_turns):
            if idx:
                time.sleep(args.short_gap)
            samples.append(turn('seed' if idx == 0 else 'read'))
        split = time.time_ns()
        assert capacity() == active_after
        print(
            f'{args.policy} replica {number}: {len(samples)} successful short turns, starting {args.long_gap}s wall wait',
            flush=True,
        )
        deadline = time.monotonic() + args.long_gap
        while remaining := max(0, deadline - time.monotonic()):
            time.sleep(min(remaining, 10))
        assert capacity() == 0, 'old idle timeout must expire before resumed turn'
        resumed = turn('read after idle')
        end = time.time_ns()
        assert capacity() == active_after

        # A is waiting on a model response after touching the sandbox; B finishes on the same workspace.
        with ThreadPoolExecutor(max_workers=1) as peer:
            holder = peer.submit(turn, 'hold-peer')
            try:
                assert waiting.wait(55)
                peer_ms = turn('concurrent peer')
                assert capacity() == 1
            finally:
                release.set()
            hold_ms = holder.result(70)
        assert capacity() == active_after
        _data(client.put('/api/v1/assistant/sandbox', json={'enabled': False}))
        assert capacity() == 0
        print(f'{args.policy} replica {number}: resume and overlapping turns verified', flush=True)
    events = [json.loads(line) for line in (root / 'events.jsonl').read_text().splitlines()]
    sandbox_events = [e for e in events if e['Actor']['Attributes'].get('langbot.workspace_cleanup') != 'true']
    if not sandbox_events:
        raise RuntimeError(f'No measured Docker events for {tag}')
    result = {
        'tag': tag,
        'short': sample_window(sandbox_events, begin, split, samples),
        'long': sample_window(sandbox_events, split, end, [resumed]),
        'overlap_ms': [hold_ms, peer_ms],
        'after_first_peer': 1,
        'after_last_peer': active_after,
    }
    assert result['short']['starts'] == (1 if args.policy == 'ttl' else args.short_turns), result
    assert result['long']['starts'] == 1, result
    (root / 'measurements.json').write_text(json.dumps(result, indent=2))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', choices=['ttl', 'early'], required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--replicas', type=int, default=5)
    parser.add_argument('--short-turns', type=int, default=8)
    parser.add_argument('--short-gap', type=float, default=0.25)
    parser.add_argument(
        '--long-gap', type=int, default=635, help='real seconds, includes the 600s TTL and 30s reaper cadence'
    )
    args = parser.parse_args()
    if args.replicas < 1 or args.short_turns < 2 or args.short_gap < 0 or args.long_gap <= TTL + 30:
        parser.error('need replicas>=1, turns>=2, short-gap>=0 and long-gap>630')
    checkout = find_project_root().resolve()
    from langbot_plugin.box import runtime

    if checkout not in Path(runtime.__file__).resolve().parents:
        parser.error('install the SDK from the checkout being measured')
    image_id = subprocess.check_output(
        ['docker', 'image', 'inspect', '-f', '{{.Id}}', 'python:3.12-alpine'], text=True
    ).strip()
    revision = subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip()
    root = args.output.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    with ThreadPoolExecutor(max_workers=args.replicas) as workers:
        futures = [workers.submit(replica, root / f'replica-{n}', n, args) for n in range(args.replicas)]
        runs = [f.result() for f in futures]
    result = {
        'revision': revision,
        'python': platform.python_version(),
        'image_id': image_id,
        'policy': args.policy,
        'ttl_sec': TTL,
        'replicas': args.replicas,
        'short_gap': args.short_gap,
        'long_gap': args.long_gap,
        'overlap_verified': len(runs),
    }
    for case in ('short', 'long'):
        times = sorted(ms for run in runs for ms in run[case]['request_ms'])
        seconds = sum(run[case]['seconds'] for run in runs)
        result[case] = {
            'n': len(times),
            'p50_ms': times[math.ceil(0.50 * len(times)) - 1],
            'p95_ms': times[math.ceil(0.95 * len(times)) - 1],
            'starts': sum(run[case]['starts'] for run in runs),
            'container_seconds': seconds,
            'container_seconds_per_1000_turns': 1000 * seconds / len(times),
        }
    (root / 'summary.json').write_text(json.dumps(result, indent=2))
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main()
