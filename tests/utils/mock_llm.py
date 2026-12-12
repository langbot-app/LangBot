"""On-demand OpenAI-compatible HTTP server for pytest."""

import json
import threading
import time

import pytest

from tools.base.fake_llm import DEFAULT_SCENARIOS, MockServer


class _MockLLM(MockServer):
    # Let server_close() join handlers still finishing their JSONL writes.
    daemon_threads = False

    @property
    def base_url(self) -> str:
        return f'http://127.0.0.1:{self.server_port}/v1'

    def records(self, expected: int = 0, *, timeout: float = 2) -> list[dict]:
        """Read all completed requests, waiting for at least expected records."""
        # A client may receive its response just before the handler logs it.
        deadline = time.monotonic() + timeout
        while True:
            with self.record_lock, self.record_path.open(encoding='utf-8') as stream:
                lines = stream.readlines()
            if len(lines) >= expected:
                return [json.loads(line) for line in lines]
            if time.monotonic() >= deadline:
                pytest.fail(f'Expected at least {expected} requests, found {len(lines)} in {self.record_path}')
            time.sleep(0.01)


@pytest.fixture
def mock_llm(tmp_path_factory, request):
    """Start an isolated backend per call using the tools.runners.mock_llm scenario format."""

    def start(scenarios: dict | None = None) -> _MockLLM:
        if scenarios is None:
            scenarios = json.loads(DEFAULT_SCENARIOS.read_text(encoding='utf-8'))
        record_path = tmp_path_factory.mktemp('mock-llm') / 'requests.jsonl'
        record_path.touch()
        server = _MockLLM(('127.0.0.1', 0), scenarios, record_path)
        request.addfinalizer(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
        thread.start()
        request.addfinalizer(thread.join)
        request.addfinalizer(server.shutdown)
        return server

    return start
