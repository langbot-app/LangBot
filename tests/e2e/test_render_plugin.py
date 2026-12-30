import base64
import json
import os
import shutil
import time
from io import BytesIO

import pytest
import yaml
from PIL import Image

from tests.e2e.utils.runner_runtime import init_and_auth, install_plugin
from tools.base.http_bot import signed_headers


@pytest.mark.e2e
@pytest.mark.skipif(not os.getenv('LANGBOT_TEST_RENDER_URL'), reason='needs a local renderer')
def test_plugin_render_html_and_reply(runner_client, runner_e2e_tmpdir, tmp_path):
    client = runner_client
    token = init_and_auth(client)
    headers = {'Authorization': f'Bearer {token}'}
    root = tmp_path / 'plugin'
    command = root / 'commands'
    command.mkdir(parents=True)
    fixture = runner_e2e_tmpdir / 'agent-runner-qa-package'
    manifest = yaml.safe_load((fixture / 'manifest.yaml').read_text())
    manifest['metadata']['name'] = 'render-qa'
    manifest['spec']['components'] = {'Command': {'fromDirs': [{'path': 'commands/'}]}}
    manifest['spec']['permissions'] = {'workspace_operations': ['render.html'], 'capabilities': ['bot.message.send']}
    (root / 'manifest.yaml').write_text(yaml.safe_dump(manifest))
    shutil.copytree(fixture / 'assets', root / 'assets')
    shutil.copy(fixture / 'main.py', root)
    component = {
        'apiVersion': 'v1',
        'kind': 'Command',
        'metadata': {'name': 'renderqa', 'label': {'en_US': 'Render'}, 'description': {'en_US': 'Render test'}},
        'spec': {},
        'execution': {'python': {'path': 'renderqa.py', 'attr': 'RenderQA'}},
    }
    (command / 'renderqa.yaml').write_text(yaml.safe_dump(component))
    (command / 'renderqa.py').write_text("""from langbot_plugin.api.definition.components.command.command import Command
from langbot_plugin.api.entities.builtin.command.context import CommandReturn
from langbot_plugin.api.entities.builtin.platform.message import Image, MessageChain

class RenderQA(Command):
    async def initialize(self):
        await super().initialize()
        @self.subcommand('')
        async def handle(self, ctx):
            response = await self.plugin.workspace.render_html('<b>Plugin QA</b>')
            await ctx.reply(MessageChain([Image(url=response['result']['image'])]))
            yield CommandReturn()
""")
    package = shutil.make_archive(str(tmp_path / 'renderqa'), 'zip', root)
    from pathlib import Path

    install_plugin(client, token, Path(package), runner_id='plugin:e2e/render-qa')

    def data(response):
        assert response.status_code == 200, response.status_code
        payload = response.json()
        assert payload['code'] == 0, payload['code']
        return payload['data']

    data(
        client.put(
            '/api/v1/workspaces/current/services/render',
            headers=headers,
            json={'services': {'render': {'provider': 'custom', 'url': os.environ['LANGBOT_TEST_RENDER_URL']}}},
        )
    )
    deadline = time.monotonic() + 45
    while not any(
        item['id'] == 'plugin:e2e/render-qa'
        for item in data(client.get('/api/v1/agents/_/metadata', headers=headers))['command_processors']
    ):
        assert time.monotonic() < deadline, 'Command plugin did not register'
        time.sleep(0.5)
    processor = data(
        client.post(
            '/api/v1/agents',
            headers=headers,
            json={'name': 'Render test', 'kind': 'command_processor', 'component_ref': 'plugin:e2e/render-qa'},
        )
    )['uuid']
    bot = data(
        client.post(
            '/api/v1/platform/bots',
            headers=headers,
            json={
                'name': 'Render test',
                'adapter': 'http_bot',
                'enable': True,
                'adapter_config': {'signature_required': True, 'inbound_secret': 'qa-sign'},
                'command_settings': {'processors': [{'processor_uuid': processor}]},
            },
        )
    )['uuid']
    body = json.dumps(
        {
            'session_type': 'person',
            'session_id': 'qa',
            'sender_id': 'qa',
            'message': [{'type': 'Plain', 'text': '/renderqa'}],
        }
    ).encode()
    reply = data(client.post(f'/bots/{bot}/sync', content=body, headers=signed_headers(body, 'qa-sign')))
    part = next(item for item in reply['message'] if item['type'] == 'Image')
    image = base64.b64decode(part['base64'].split(',')[-1])
    with Image.open(BytesIO(image)) as picture:
        assert picture.width == 1600
    (tmp_path / 'plugin-reply.png').write_bytes(image)
