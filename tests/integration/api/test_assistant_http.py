"""Assistant HTTP actions with a local workspace, SQLite and a scripted model."""

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message
from quart import Quart

from langbot.pkg.api.http.controller.groups.assistant import AssistantRouterGroup
from tests.integration.api.test_workspaces import _auth, new_workspace_api, workspace_api  # noqa: F401
from tests.unit_tests.api.test_assistant_runs import script

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def assistant_api(workspace_api):  # noqa: F811
    ap, _, _, token = workspace_api
    app = Quart(__name__)
    await AssistantRouterGroup(ap, app).initialize()
    web = app.test_client()

    async def request(path, body=None, *, expected=200):
        response = await web.open(
            '/api/v1/assistant' + path, method='GET' if body is None else 'POST', headers=_auth(token), json=body
        )
        assert response.status_code == expected
        payload = await response.get_json()
        if expected != 200:
            assert payload['code'] == 'model_unavailable'
            return
        assert payload['code'] == 0
        return payload['data']

    return ap, request


async def test_assistant_recommendation_must_resolve_to_a_tool_capable_local_model(assistant_api):
    ap, request = assistant_api
    ap.space_service = SimpleNamespace(get_recommended_assistant_model=AsyncMock(return_value={'uuid': 'ranked'}))
    model = SimpleNamespace(model_entity=SimpleNamespace(name='Delivery desk', abilities=['func_call']))
    lookup = AsyncMock(return_value=model)
    ap.model_mgr = SimpleNamespace(get_model_by_uuid=lookup)
    assert await request('/recommended-model') == {'uuid': 'ranked', 'name': 'Delivery desk'}
    assert lookup.await_args.args[1] == 'ranked'
    model.model_entity.abilities.clear()
    await request('/recommended-model', expected=503)


@pytest.mark.parametrize('stop', [False, True], ids=['steer', 'stop'])
async def test_change_direction_during_an_http_turn(assistant_api, stop):
    ap, request = assistant_api
    provider = SimpleNamespace()
    model = SimpleNamespace(
        provider=provider, model_entity=SimpleNamespace(name='local', abilities=['func_call'], extra_args={})
    )
    ap.space_service = SimpleNamespace(get_recommended_assistant_model=AsyncMock(return_value={'uuid': 'local'}))
    ap.model_mgr = SimpleNamespace(get_model_by_uuid=AsyncMock(return_value=model))
    started, release = asyncio.Event(), asyncio.Event()

    async def pause():
        started.set()
        await release.wait()
        return Message(role='assistant', content=' answer')

    seen = script(provider, pause, Message(role='assistant', content='Revised answer'))
    created = await request('/conversations', {})
    path = '/conversations/' + created['uuid']
    pending = asyncio.create_task(request(path + '/turn', {'text': 'Check the draft', 'revision': 0}))
    try:
        await asyncio.wait_for(started.wait(), 10)
        queued = await request(path + '/steer', {'text': 'Use the second draft'})
        assert queued['queued'] == ['Use the second draft']
        assert (await request(path))['queued'] == queued['queued']
        if stop:
            stopped = await asyncio.wait_for(request(path + '/stop', {'revision': 1}), 10)
            assert stopped['status'] == 'failed' and stopped['error'] == 'stopped'
        else:
            release.set()
        finished = await asyncio.wait_for(pending, 10)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 10)

    saved = await request(path)
    assert saved['messages'] == finished['messages']
    assert saved['status'] == finished['status'] == ('failed' if stop else 'ready')
    if stop:
        assert len(seen) == 1
        assert saved['error'] == 'stopped'
        assert [message['content'] for message in saved['messages']] == [
            'Check the draft',
            'Partial',
            'Use the second draft',
        ]
        resumed = await request(path + '/turn', {'text': 'Continue', 'revision': saved['revision']})
        assert resumed['status'] == 'ready' and resumed['messages'][-1]['content'] == 'Revised answer'
    else:
        assert len(seen) == 2 and seen[1][-1].content == 'Use the second draft'
        assert [message['content'] for message in saved['messages']] == [
            'Check the draft',
            'Partial answer',
            'Use the second draft',
            'Revised answer',
        ]


async def test_restore_assistant_checkpoint_on_an_empty_runtime(assistant_api, tmp_path, monkeypatch):
    """Exercise the SDK's actual file transfer, without starting a Docker session."""
    from langbot_plugin.box.workspace_storage import durable_owner
    from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV
    from langbot.pkg.api.context import ExecutionContext
    from langbot.pkg.box.service import BoxService
    from langbot.pkg.storage.mgr import StorageMgr
    from tests.unit_tests.box.test_workspace_checkpoints import endpoint
    from tests.utils.box import FakeBackend

    ap, request = assistant_api
    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / 'transfer'))
    ap.instance_config.data['storage'] = {'use': 'persistent', 'content': {'backend': 'database'}}
    ap.instance_config.data['box'] = {
        'enabled': True,
        'backend': 'docker',
        'assistant_workspace_checkpoints': True,
        'local': {'image': 'python:3.12-alpine', 'workspace_quota_mb': 64, 'profile': 'offline'},
    }
    binding = await ap.workspace_service.get_execution_binding()
    execution = ExecutionContext(binding.instance_uuid, binding.workspace_uuid, binding.placement_generation)
    owner = durable_owner(BoxService.action_context(execution), 'assistant')
    directory = 'data/workspaces/.langbot-durable-workspaces/' + owner
    source, target = tmp_path / 'source', tmp_path / 'target'
    original = source / directory / 'report.txt'
    original.parent.mkdir(parents=True, mode=0o700)
    contents = 'first version — 数据\n'.encode()
    original.write_bytes(contents)
    adapters = [FakeBackend(ap.logger), FakeBackend(ap.logger)]
    for adapter in adapters:
        adapter.name = 'docker'
        adapter.supports_workspace_checkpoints = True

    ap.storage_mgr = StorageMgr(ap)
    try:
        async with endpoint(source, execution, backend=adapters[0]) as first:
            ap.box_service = BoxService(ap, client=first)
            ap.box_service._available = True
            checkpoint = await request('/sandbox/checkpoint', {})
            assert checkpoint['new_blobs'] == 1 and checkpoint['entries'] == 1
            revision = checkpoint['revision']
            original.write_bytes(b'local changes')
            listing = await request('/sandbox/versions', {'action': 'list'})
            assert listing['branches'] == {'main': revision}
            version = await request('/sandbox/versions', {'action': 'read', 'version': revision, 'path': 'report.txt'})
            assert base64.b64decode(version['content_base64']) == contents
        async with endpoint(target, execution, backend=adapters[1]) as second:
            ap.box_service = BoxService(ap, client=second)
            ap.box_service._available = True
            assert not (target / directory / 'report.txt').exists()
            restored = await request('/sandbox/restore', {})
            assert restored['entries'] == 1 and restored['transfer_bytes'] > 0
            assert (target / directory / 'report.txt').read_bytes() == contents
            assert original.read_bytes() == b'local changes'
            assert all(not adapter.start_calls and not adapter.exec_calls for adapter in adapters)
    finally:
        await ap.storage_mgr.shutdown()
