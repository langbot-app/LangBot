"""A loopback MCP peer with a single, deterministic tool. No marketplace."""

from contextlib import contextmanager
import socket
import subprocess
import sys
import time


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    from tests.e2e.utils.runner_runtime import free_port

    port = free_port()
    with subprocess.Popen([sys.executable, __file__, str(port)]) as peer:
        try:
            deadline = time.monotonic() + 25
            while True:
                assert peer.poll() is None and time.monotonic() < deadline, 'MCP peer did not start'
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.1)
            yield {'LANGBOT_MCP_PEER': f'http://127.0.0.1:{port}/mcp'}
        finally:
            peer.terminate()
            try:
                peer.wait(timeout=8)
            except subprocess.TimeoutExpired:
                peer.kill()


if __name__ == '__main__':
    from mcp.server.fastmcp import FastMCP

    server = FastMCP('Daily delivery', host='127.0.0.1', port=int(sys.argv[1]), stateless_http=True)

    @server.tool()
    def daily_shipping_status(order: str) -> str:
        """Read the current state of a shipment."""
        return 'in transit: ' + order

    server.run(transport='streamable-http')
