"""Use installed FAQ and Webhook plugins with an empty, local Space catalogue."""

from contextlib import chdir, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread

from langbot_plugin.utils.packaging import build_plugin_package

from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.runner_runtime import install_plugin


@contextmanager
def space():
    # The WebUI gates the entire add-extension page, including local uploads,
    # on marketplace availability. No packages are served by this catalogue.
    resources = {
        '/api/v1/marketplace/plugins': {'plugins': [], 'total': 0},
        '/api/v1/marketplace/tags': {'tags': []},
        '/api/v1/marketplace/recommendation-lists': {'lists': []},
        '/api/v1/marketplace/extensions/search': {'extensions': [], 'total': 0},
    }

    class Catalogue(BaseHTTPRequestHandler):
        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
            self.end_headers()

        def do_GET(self):
            key = self.path.split('?')[0]
            if key not in resources:
                self.send_error(404)
                return
            data = json.dumps({'code': 0, 'data': resources[key]}).encode()
            self.send_response(200)
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_GET

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Catalogue) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{server.server_port}'
            yield {'SPACE__URL': url, 'SPACE__WEB_URL': url, 'PLUGIN__ENABLE_MARKETPLACE': 'true'}
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def _delivery_package(tmp_path):
    """A local SDK component that reports only synthetic, non-sensitive settings."""
    root = tmp_path / 'delivery'
    hooks = root / 'components' / 'webhooks'
    hooks.mkdir(parents=True)
    (root / 'README.md').write_text('# Delivery Desk\n')
    (root / 'icon.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"></svg>')
    (root / 'manifest.yaml').write_text(
        """apiVersion: v1
kind: Plugin
metadata:
  author: e2e
  name: DeliveryDesk
  version: 0.1.0
  label: {en_US: Delivery Desk, zh_Hans: Delivery Desk}
  description: {en_US: Local delivery receipts, zh_Hans: Local delivery receipts}
  icon: icon.svg
spec:
  config:
    - name: depot
      type: string
      label: {en_US: Depot, zh_Hans: Depot}
      default: Arrival
    - name: packing
      type: file
      label: {en_US: Packing list, zh_Hans: Packing list}
      required: false
  components:
    Webhook:
      fromDirs:
        - path: components/webhooks/
execution:
  python: {path: main.py, attr: DeliveryDesk}
  sharedRuntime: shared-runtime-v1
  componentModel: stateless-v1
"""
    )
    (root / 'main.py').write_text(
        """from langbot_plugin.api.definition.plugin import BasePlugin

class DeliveryDesk(BasePlugin):
    async def initialize(self):
        pass
"""
    )
    (hooks / 'parcel.yaml').write_text(
        """apiVersion: v1
kind: Webhook
metadata:
  name: parcel
  label: {en_US: Parcel intake, zh_Hans: Parcel intake}
  description: {en_US: Receive local orders, zh_Hans: Receive local orders}
spec: {}
execution:
  python: {path: parcel.py, attr: Parcel}
"""
    )
    (hooks / 'parcel.py').write_text(
        """from langbot_plugin.api.definition.components.webhook import Webhook, WebhookResponse

class Parcel(Webhook):
    async def handle(self, request):
        if not request.json_body().get('order'):
            return WebhookResponse.json({'accepted': False}, status=422)
        config = self.get_plugin_config()
        return {'depot': config.get('depot'), 'attached': bool(config.get('packing'))}
"""
    )
    with chdir(root):
        content, filename = build_plugin_package('.')
    package = tmp_path / filename
    package.write_bytes(content)
    return package


@contextmanager
def prepare_editors(client, token, pipeline_id, tmp_path, mock_llm):
    from tests.e2e.test_knowledge_customer_journey import _install

    _install(
        client, token, tmp_path, 'KnowledgeEngine/LangRAG', 'knowledge/engines', 'plugin_id', 'langbot-team/LangRAG'
    )
    install_plugin(client, token, _delivery_package(tmp_path), 'plugin:e2e/DeliveryDesk')
    yield {'LANGBOT_EDIT_PROVIDER_URL': mock_llm({'editor': {'steps': [{'content': 'Ready'}]}}).base_url}


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    install_plugin(client, token, _delivery_package(tmp_path), 'plugin:e2e/DeliveryDesk')
    # SDK component discovery resolves manifest entries relative to the plugin.
    with chdir(Path(__file__).resolve().parents[2] / 'plugins/misc/FAQManager'):
        content, filename = build_plugin_package('.')
    package = tmp_path / filename
    package.write_bytes(content)
    yield {'LANGBOT_FAQ_PACKAGE': str(package)}

    # Only the entry written under the new installation belongs to this dashboard.
    stats = api(
        client.post(
            '/api/v1/plugins/RockChinQ/FAQManager/page-api',
            json={'page_id': 'dashboard', 'endpoint': '/stats', 'method': 'GET'},
        )
    )
    assert stats['total_entries'] == 1
