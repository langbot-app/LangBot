"""Local Space catalogue and an installed dynamic tool picker for Chromium."""

from contextlib import chdir, contextmanager
import json
from threading import Thread

import yaml
from langbot_plugin.utils.packaging import build_plugin_package
from werkzeug.serving import make_server
from werkzeug.wrappers import Request, Response

from tests.daily.browser_pluginpages import _delivery_package
from tests.daily.browser_support import install_local_agent
from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.runner_runtime import install_plugin

MODELS = [
    {'uuid': '94b33234-8d41-41a9-9461-c61a37762d16', 'model_id': 'dispatch-slow'},
    {'uuid': '6ffd7085-584a-42b5-bb0b-196fad4b27f3', 'model_id': 'dispatch-ready'},
]


@contextmanager
def space():
    # Return the unhealthy entry first in the sync catalogue. The ranked
    # recommendation and the health of each row must survive reordering.
    calls = []
    catalogue = [dict(item, category='chat', provider='openai', status='active') for item in MODELS]
    ranked = [
        dict(item, input_credits=1, output_credits=2, availability={'up': i == 1, 'latency_ms': 120 + i})
        for i, item in reversed(list(enumerate(catalogue)))
    ]

    @Request.application
    def handle(request):
        if request.method != 'GET':
            return Response(status=405)
        if request.path == '/api/v1/models':
            calls.append('sync')
            models = catalogue
        elif request.path == '/api/v1/models/selection':
            calls.append(request.args.get('category', 'all'))
            models = ranked
        else:
            return Response(status=404)
        return Response(json.dumps({'code': 0, 'data': {'models': models}}), mimetype='application/json')

    with make_server('127.0.0.1', 0, handle, threaded=True) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {'SPACE__URL': f'http://127.0.0.1:{server.server_port}'}
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
    assert {'sync', 'all', 'chat'} <= set(calls)


@contextmanager
def prepare(client, token, pipeline_id, tmp_path, mock_llm):
    runner = install_local_agent(client, token, tmp_path)
    _delivery_package(tmp_path)
    root = tmp_path / 'delivery'
    manifest = root / 'manifest.yaml'
    spec = yaml.safe_load(manifest.read_text())
    spec['spec']['config'].append(
        {
            'name': 'selected_tools',
            'type': 'tools-selector',
            'label': {'en_US': 'Shipping tools', 'zh_Hans': 'Shipping tools'},
            'default': [],
            'required': False,
        }
    )
    manifest.write_text(yaml.safe_dump(spec, sort_keys=False))
    with chdir(root):
        content, name = build_plugin_package('.')
    package = tmp_path / name
    package.write_bytes(content)
    install_plugin(client, token, package, 'plugin:e2e/DeliveryDesk')
    yield {'LANGBOT_DISCOVERY_RUNNER': runner, 'LANGBOT_DISCOVERY_MODEL': MODELS[1]['uuid']}
    config = api(client.get('/api/v1/plugins/e2e/DeliveryDesk/config'))['config']
    assert len(config['selected_tools']) == 1 and 'qa_boundary_tool' in config['selected_tools'][0]
    models = api(client.get('/api/v1/provider/models/llm'))['models']
    assert sorted((m['uuid'], m['name']) for m in models if m['name'].startswith('dispatch-')) == sorted(
        (m['uuid'], m['model_id']) for m in MODELS
    )
