"""Install SDK packages from a private Space catalogue and an in-memory release peer."""

from collections import Counter
from contextlib import chdir, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from zipfile import ZipFile

from langbot_plugin.utils.packaging import build_plugin_package

from tests.daily.browser_pluginpages import _delivery_package
from tests.e2e.test_external_runners_protocol_e2e import api


def _packages():
    with TemporaryDirectory() as temp:
        root = Path(temp)
        first = _delivery_package(root).read_bytes()
        plugin = root / 'delivery'
        manifest = plugin / 'manifest.yaml'
        manifest.write_text(manifest.read_text().replace('version: 0.1.0', 'version: 0.2.0'))
        hook = plugin / 'components/webhooks/parcel.py'
        hook.write_text(hook.read_text().replace("return {'depot':", "return {'revision': 2, 'depot':"))
        with chdir(plugin):
            second, _ = build_plugin_package('.')
        return {'0.1.0': first, '0.2.0': second}


@contextmanager
def space():
    packages = _packages()
    downloaded = []
    prefix = '/api/v1/marketplace'
    plugin = prefix + '/plugins/e2e/DeliveryDesk'
    download = prefix + '/plugins/download/e2e/DeliveryDesk/'
    profiles = {
        prefix + '/plugins': {'plugins': [], 'total': 0},
        prefix + '/tags': {'tags': []},
        prefix + '/recommendation-lists': {'lists': []},
        prefix + '/extensions/search': {'extensions': [], 'total': 0},
        plugin: {
            'plugin': {
                'author': 'e2e',
                'name': 'DeliveryDesk',
                'plugin_id': 'e2e/DeliveryDesk',
                'label': {'en_US': 'Delivery Desk'},
                'description': {'en_US': 'Local delivery receipts'},
                'latest_version': '0.2.0',
                'compatible_version': '0.2.0',
            }
        },
        plugin + '/versions': {'versions': [{'version': v, 'compatible': True} for v in packages]},
    }

    class Market(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, body=b'', mime='application/json'):
            self.send_response(code)
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Methods', 'GET,POST,OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self.reply(204)

        def do_GET(self):
            path = self.path.split('?')[0]
            if path in profiles:
                self.reply(200, json.dumps({'code': 0, 'data': profiles[path]}).encode())
            elif path.startswith(download) and (version := path.removeprefix(download)) in packages:
                downloaded.append(version)
                self.reply(200, packages[version], 'application/octet-stream')
            elif path == plugin + '/resources/icon':
                self.reply(200, b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>', 'image/svg+xml')
            else:
                self.reply(404)

        do_POST = do_GET

    with ThreadingHTTPServer(('127.0.0.1', 0), Market) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{server.server_port}'
            yield {'SPACE__URL': url, 'SPACE__WEB_URL': url, 'PLUGIN__ENABLE_MARKETPLACE': 'true'}
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
    assert downloaded == ['0.1.0', '0.2.0']


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    root = tmp_path / 'core'
    _delivery_package(tmp_path)
    plugin = tmp_path / 'delivery'
    manifest = plugin / 'manifest.yaml'
    manifest.write_text(
        manifest.read_text().replace('name: DeliveryDesk', 'name: ReleaseDesk').replace('Delivery Desk', 'Release Desk')
    )
    with chdir(plugin):
        content, _ = build_plugin_package('.')
    (root / 'release.lbpkg').write_bytes(content)
    with ZipFile(root / 'skill.zip', 'w') as archive:
        archive.writestr(
            'orders-main/docs/parcel-guide/SKILL.md',
            '---\nname: parcel-guide\ndescription: Shipping guide\n---\n\nUse the north depot.',
        )
        archive.writestr('orders-main/docs/parcel-guide/references/zones.txt', 'Delivery zone 71')
        archive.writestr(
            'orders-main/docs/neighbor/SKILL.md', '---\nname: neighbor\ndescription: Other\n---\n\nOther guide.'
        )
    yield {}
    events = Counter((root / 'catalog-events.txt').read_text().splitlines())
    assert events == {'refs': 1, 'releases': 1, 'assets': 2, 'package': 1, 'skill': 3}
    path = '/api/v1/skills/parcel-guide'
    skill = api(client.get(path))['skill']
    resp = client.get(path + '/package', params={'revision': skill['revision']})
    assert resp.status_code == 200 and resp.headers['X-LangBot-Skill-Revision'] == skill['revision']
    with ZipFile(BytesIO(resp.content)) as archive:
        assert sorted(archive.namelist()) == ['SKILL.md', 'references/zones.txt']
        assert archive.read('references/zones.txt') == b'Delivery zone 71'
    assert api(client.get('/api/v1/plugins/e2e/DeliveryDesk/config'))['config']['depot'] == 'Harbor 71'
