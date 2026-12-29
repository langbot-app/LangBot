"""Text-only Skill archives and a deterministic loopback MCP peer."""

from contextlib import contextmanager
from io import BytesIO
import socket
import subprocess
import sys
import time
from zipfile import ZipFile


def _skill_archives(directory):
    directory.mkdir()
    for name in ('hold-guide', 'parcel-guide', 'returns-guide', 'customs-guide'):
        with ZipFile(directory / f'{name}.zip', 'w') as archive:
            for slug in (name, f'spare-{name}'):
                archive.writestr(
                    f'{slug}/SKILL.md',
                    f'---\nname: {slug}\ndescription: Dispatch policy\n---\n\nFollow {slug}.',
                )
                archive.writestr(f'{slug}/references/zones.txt', f'Zone 17 for {slug}.')


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    from tests.e2e.test_external_runners_protocol_e2e import api
    from tests.e2e.utils.runner_runtime import free_port

    archives = tmp_path / 'skill-archives'
    _skill_archives(archives)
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
            yield {'LANGBOT_MCP_PEER': f'http://127.0.0.1:{port}/mcp', 'LANGBOT_SKILL_ARCHIVES': str(archives)}
        finally:
            peer.terminate()
            try:
                peer.wait(timeout=8)
            except subprocess.TimeoutExpired:
                peer.kill()

    # Verify the published ZIP separately from the browser's editor and file tree.
    for name, description in [('parcel-guide', 'Dispatch policy'), ('returns-guide', 'Updated return policy')]:
        path = f'/api/v1/skills/{name}'
        skill = api(client.get(path))['skill']
        assert api(client.get(path + '/preview'))['instructions'] == f'Follow {name}.'
        package = client.get(path + '/package', params={'revision': skill['revision']})
        assert package.status_code == 200
        assert package.headers['X-LangBot-Skill-Revision'] == skill['revision']
        with ZipFile(BytesIO(package.content)) as archive:
            assert sorted(archive.namelist()) == ['SKILL.md', 'references/zones.txt']
            assert f'description: {description}' in archive.read('SKILL.md').decode()
            assert archive.read('references/zones.txt') == f'Zone 17 for {name}.'.encode()


if __name__ == '__main__':
    from mcp.server.fastmcp import FastMCP

    server = FastMCP('Daily delivery', host='127.0.0.1', port=int(sys.argv[1]), stateless_http=True)

    @server.tool()
    def daily_shipping_status(order: str) -> str:
        """Read the current state of a shipment."""
        return 'in transit: ' + order

    @server.resource('daily://shipping/status', mime_type='text/plain')
    def parcel_status() -> str:
        return 'Parcel CX401 arrived at locker 27.'

    @server.resource('daily://shipping/manifest', mime_type='text/plain')
    def manifest() -> str:
        # The UI preview budget ends one byte into the next three-byte character.
        return '箱' * 21_846 + 'END'

    @server.resource('daily://shipping/scan', mime_type='application/octet-stream')
    def scan() -> bytes:
        return b'\x00\xffparcel-scan'

    server.run(transport='streamable-http')
