"""Exercise the administrator API against a real sleeping workspace."""

import base64
import datetime as dt
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import quart
from langbot_plugin.box.errors import BoxValidationError
from langbot_plugin.box.client import WorkspaceOperation
from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV

from langbot.pkg.api.application import ApplicationAPI, ApplicationAPIException
from langbot.pkg.api.application.assistant_operations import operations
from langbot.pkg.api.authz import permissions_for_role
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.controller.groups.assistant import AssistantRouterGroup
from langbot.pkg.api.http.service import assistant_tools
from langbot.pkg.box.assistant import AssistantSandbox
from langbot.pkg.box.checkpoints import WorkspaceCheckpoints
from langbot.pkg.box.service import BoxService
from langbot.pkg.provider.tools.loaders.native import NativeToolLoader
from tests.utils.artifact_store import _artifact_store  # noqa: F401

from tests.unit_tests.box.test_workspace_checkpoints import endpoint


@pytest.fixture
async def docker_app(tmp_path, artifact_store, monkeypatch):
    if os.getenv('LANGBOT_TEST_WORKSPACE_CHECKPOINT') != '1':
        pytest.skip('requires the local Docker test image')
    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / 'packets'))
    context = RequestContext(
        instance_uuid='workspace-api',
        placement_generation=1,
        auth_type='user-token',
        request_id='test',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='operator'),
        workspace=WorkspaceContext(
            '00000000-0000-0000-0000-000000000001', 'member', 'owner', permissions_for_role('owner')
        ),
    )
    ap = await artifact_store(SimpleNamespace(), context)
    ap.instance_config.data['box'] = {
        'enabled': True,
        'backend': 'docker',
        'assistant_workspace_checkpoints': True,
        'local': {'image': 'python:3.12-alpine', 'workspace_quota_mb': 64, 'profile': 'offline'},
    }
    ap.application_api = ApplicationAPI(ap, operations=operations())

    ap.tool_mgr = SimpleNamespace(native_tool_loader=NativeToolLoader(ap))
    return ap, context


@pytest.fixture
async def docker_project(tmp_path, docker_app):
    ap, context = docker_app
    async with endpoint(tmp_path / 'rpc', context, config=ap.instance_config.data['box']) as client:
        ap.box_service = service = BoxService(ap, client=client)
        service._available = True
        # Use the actual assistant entrypoint. Its preamble creates a guest-owned .home.
        async with service.assistant.turn():
            result = await assistant_tools.execute_tool(
                ap,
                context,
                'exec',
                {'command': 'test -d "$HOME" && mkdir /workspace/sub && echo hello > /workspace/sub/start'},
            )
            assert result['ok'], result
        await ap.application_api.execute('assistant.sandbox.checkpoint', context, {})
        yield service, context


async def test_upgrade_reopens_existing_guest_files_and_home(tmp_path, docker_app):
    ap, context = docker_app
    config = ap.instance_config.data['box']

    async def command(script):
        async with ap.box_service.assistant.turn():
            result = await assistant_tools.execute_tool(ap, context, 'exec', {'command': 'cd /workspace && ' + script})
            assert result['ok'], result
            return result['stdout'].strip()

    # The previous deployment used the image's user. Keep the same volume and database.
    config['assistant_workspace_checkpoints'] = False
    async with endpoint(tmp_path / 'rpc', context, config=config) as client:
        ap.box_service = BoxService(ap, client=client)
        ap.box_service._available = True
        await command(
            'printf old > note && mkdir -p "$HOME/cache" && printf keep > "$HOME/cache/entry" '
            '&& printf original > linked && ln linked other && ln -s note pointer'
        )

    config['assistant_workspace_checkpoints'] = True
    async with endpoint(tmp_path / 'rpc', context, config=config) as client:
        ap.box_service = BoxService(ap, client=client)
        ap.box_service._available = True
        assert (
            await command('cat note "$HOME/cache/entry" && printf next > note && touch "$HOME/cache/new"') == 'oldkeep'
        )
        # A multi-link file must keep its owner. Once unlinked, the next cold
        # start can adopt the remaining file instead of trusting a stale marker.
        assert await command('stat -c %u linked && rm other && test -L pointer && rm pointer') == '0'
        assert await command('cat linked && printf single > linked') == 'original'
        assistant = ap.box_service.assistant
        head = await assistant.checkpoint(context)
        await assistant.versions(
            context,
            WorkspaceOperation(
                action='edit', expected_revision=head['revision'], path='note', text='next', replacement='edited'
            ),
        )
        assert await command('test -e "$HOME/cache/new" && cat note "$HOME/cache/entry"') == 'editedkeep'


async def test_project_api_has_one_authority_and_does_not_resume_compute(docker_project, monkeypatch):
    service, context = docker_project
    client, api = service.client, service.ap.application_api
    app = quart.Quart(__name__)
    router = AssistantRouterGroup(service.ap, app)
    router._authenticate_account = AsyncMock(return_value=(SimpleNamespace(uuid='operator'), 'test@example.invalid'))
    viewer = replace(
        context, workspace=replace(context.workspace, role='viewer', permissions=permissions_for_role('viewer'))
    )
    router._resolve_account_context = AsyncMock(return_value=viewer)
    await router.initialize()
    web = app.test_client()

    async def operation(action, *, status=200, **params):
        response = await web.post(
            '/api/v1/assistant/sandbox/versions',
            headers={'Authorization': 'Bearer synthetic'},
            json={'action': action, **params},
        )
        body = await response.get_json()
        assert response.status_code == status, body
        return body.get('data')

    with monkeypatch.context() as patch:
        patch.setattr(client, 'create_session', AsyncMock(side_effect=AssertionError('unexpected sandbox')))
        await operation('list', status=403)
        router._resolve_account_context.return_value = context
        state = await operation('list')
        assert {'search', 'edit', 'read', 'files', 'write', 'diff', 'fork'} <= set(state['actions'])
        version = state['branches']['main']
        fork = await operation('fork', branch='before', version=version, expected_revision=state['revision'])
        data = base64.b64encode(b'aaa\nsecond').decode()
        old_use = dt.datetime.now(dt.UTC) - dt.timedelta(days=60)
        await service.assistant._set_last_used(context.workspace_uuid, old_use)
        write = dict(expected_revision=fork['revision'], path='note', content_base64=data)
        router._resolve_account_context.return_value = viewer
        await operation('write', status=403, **write)
        router._resolve_account_context.return_value = context
        await operation('write', status=400, expected_revision=version, path='note', content_base64=data)
        for name in ('a' * 256, '文' * 86):
            await operation('write', status=400, **{**write, 'path': name})
        assert await service.assistant.last_used(context.workspace_uuid) == old_use
        assert not (await operation('list'))['checkout']
        written = await operation('write', **write)
        assert await service.assistant.last_used(context.workspace_uuid) > dt.datetime.now(dt.UTC) - dt.timedelta(
            minutes=5
        )
        await operation('write', status=400, **write)
        assert (await operation('search', version=written['branches']['main'], path='note', text='second'))[
            'lines'
        ] == [2]
        for text in ('missing', 'aa'):
            await operation(
                'edit', status=400, expected_revision=written['revision'], path='note', text=text, replacement='bug'
            )
        await operation('edit', expected_revision=written['revision'], path='note', text='second', replacement='done')
        fresh = await operation('list')
        assert fresh['branches']['before'] == version
        changes = await operation('diff', version=version)
        assert changes['entries'] == [{'path': 'note', 'change': 'added'}]
        item = await operation('read', version=fresh['branches']['main'], path='note')
        assert base64.b64decode(item['content_base64']) == b'aaa\ndone'
        assert (await client.get_status(service.action_context(context)))['capacity']['used'] == 0
        client.create_session.assert_not_awaited()
    async with service.assistant.turn():
        result = await assistant_tools.execute_tool(
            service.ap,
            context,
            'exec',
            {'command': 'cat /workspace/sub/start /workspace/note && echo saved > /workspace/from-guest'},
        )
        assert result['ok'] and result['stdout'].strip() == 'hello\naaa\ndone'
    await api.execute('assistant.sandbox.checkpoint', context, {})
    view = await operation('list')
    item = await operation('read', version=view['branches']['main'], path='from-guest')
    assert base64.b64decode(item['content_base64']) == b'saved\n'


async def test_diff_continuation_requires_the_same_head(docker_project):
    service, context = docker_project
    assistant = service.assistant

    async def do(action, **params):
        return await assistant.versions(context, WorkspaceOperation(action=action, **params))

    version = (await do('list'))['revision']
    await do('fork', version=version, branch='base', expected_revision=version)
    async with assistant.turn():
        result = await assistant.call(context, 'exec', {'command': 'cd /workspace && touch $(seq 100 200)'})
        assert result['ok']
    await assistant.checkpoint(context)
    page = await do('diff', version=version)
    assert page['next_offset'] == 100
    tail = dict(version=version, offset=page['next_offset'], expected_revision=page['revision'])
    assert (await do('diff', **tail))['entries'] == [{'path': '200', 'change': 'added'}]
    await do('write', expected_revision=page['revision'], path='001', content_base64='')
    with pytest.raises(BoxValidationError, match='Refresh'):
        await do('diff', **tail)


@pytest.mark.parametrize('hardlink', [False, True], ids=['changed-file', 'hard-link'])
async def test_guest_write_after_verification_remains_recoverable(docker_project, monkeypatch, hardlink):
    service, context = docker_project
    api = service.ap.application_api
    other = AssistantSandbox(service)  # Independent Core lock, same Runtime and checkpoint database.
    transfer = service.client.workspace_checkpoint
    previous = await api.execute('assistant.sandbox.versions', context, {'action': 'list'})
    changed = False

    async def race(*args, **kwargs):
        nonlocal changed
        receipt = await transfer(*args, **kwargs)
        if kwargs.get('verify') and not changed:
            async with other.turn():
                command = 'cd /workspace/sub && printf guest > start'
                if hardlink:
                    command += ' && ln start copy'
                result = await other.call(context, 'exec', {'command': command})
                assert result['ok'], result
            changed = True
        return receipt

    with monkeypatch.context() as patch:
        patch.setattr(service.client, 'workspace_checkpoint', race)
        with pytest.raises(ApplicationAPIException):
            await api.execute(
                'assistant.sandbox.versions',
                context,
                dict(
                    action='write', path='sub/start', expected_revision=previous['revision'], content_base64='YWRtaW4='
                ),
            )
    assert changed
    after = await api.execute('assistant.sandbox.versions', context, {'action': 'list'})
    assert not after['checkout'] and after['revision'] == previous['revision']
    async with service.assistant.turn():
        command = 'rm /workspace/sub/copy && ' if hardlink else ''
        result = await service.assistant.call(context, 'exec', {'command': command + 'cat /workspace/sub/start'})
        assert result['ok'] and result['stdout'] == 'guest'
    saved = await api.execute('assistant.sandbox.checkpoint', context, {})
    item = await api.execute(
        'assistant.sandbox.versions', context, dict(action='read', path='sub/start', version=saved['revision'])
    )
    assert base64.b64decode(item['content_base64']) == b'guest'


async def test_oversized_edit_does_not_claim_checkout(tmp_path, artifact_store):
    from langbot_plugin.box import workspace_checkpoint as codec
    from langbot_plugin.box.models import BoxSpec
    from langbot.pkg.api.context import ExecutionContext

    context = ExecutionContext(
        instance_uuid='small-page', workspace_uuid='00000000-0000-0000-0000-000000000001', placement_generation=1
    )
    store = WorkspaceCheckpoints(await artifact_store(SimpleNamespace(), context))
    spec = BoxSpec(session_id='assistant', cmd='true', workspace_quota_mb=1)
    root = tmp_path / 'files'
    root.mkdir()
    (root / 'note').write_bytes(b'old')

    async def transfer(spec, **kw):
        if kw.get('identity'):
            return 'writer', {
                'awake': False,
                'exists': True,
                'atomic_checkout': True,
                'limit': 65536,
                'max_entries': 500,
            }
        assert 'known' in kw
        return 'writer', codec.capture(root, set(kw['known']), 65536, 2**20, 500)

    saved = await store.save(context, spec, transfer)
    before = await store.current(context)
    request = WorkspaceOperation(
        action='write',
        expected_revision=saved['revision'],
        path='note',
        content_base64=base64.b64encode(b'x' * 100_000).decode(),
    )
    with pytest.raises(BoxValidationError, match='transfer limit'):
        await store.history.run(context, spec, transfer, request)
    assert await store.current(context) == before
