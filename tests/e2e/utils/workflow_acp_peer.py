"""Hold the ACP prompt until the independently committed workflow step is visible."""

import json
from pathlib import Path
import runpy
import sys
import time

root = Path(__file__).parent


def paused(lines):
    for line in lines:
        if json.loads(line).get('method') == 'session/prompt':
            (root / 'prompt').touch(exist_ok=False)
            deadline = time.monotonic() + 30
            while not (root / 'continue').exists():
                assert time.monotonic() < deadline, 'The workflow did not progress while the child was running'
                time.sleep(0.05)
        yield line


sys.stdin = paused(sys.stdin)
runpy.run_path(str(root / 'commission_acp_peer.py'), run_name='__main__')
