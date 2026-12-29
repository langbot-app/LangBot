"""Same project API against a portable checkpoint and the real native RPC."""

import base64
import datetime as dt
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.box.errors import BoxValidationError
from langbot_plugin.box.client import WorkspaceOperation
from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV

from langbot.pkg.api.application import ApplicationAPI, ApplicationAPIException
from langbot.pkg.api.application.assistant_operations import operations
from langbot.pkg.api.authz import permissions_for_role
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.box.backend_policy import validate_workspace_config, workspace_storage
from langbot.pkg.box.checkpoints import WorkspaceCheckpoints
from langbot.pkg.box.service import BoxService
from tests.utils.artifact_store import _artifact_store  # noqa: F401

from tests.unit_tests.box.test_workspace_checkpoints import endpoint


def test_native_storage_policy():
    config = {
        'backend': 'docker',
        'workspace_storage': {'provider': 'layerfs'},
        'assistant_workspace_checkpoints': True,
    }
    validate_workspace_config(config, multi_workspace=False)
    profile = workspace_storage(config)
    assert profile.mounted and 'write' in profile.native_actions
    assert not profile.supports_checkpoints('docker')
    assert not profile.compatible_client(SimpleNamespace())
    assert workspace_storage(config, managed=True).managed_pool
    for backend in ('host', 'e2b', 'opensandbox'):
        with pytest.raises(BoxValidationError):
            validate_workspace_config({**config, 'backend': backend}, multi_workspace=False)
    with pytest.raises(BoxValidationError):
        validate_workspace_config(config, multi_workspace=True)
    with pytest.raises(BoxValidationError):
        validate_workspace_config({**config, 'admission': {'required': True}}, multi_workspace=False)


@pytest.mark.parametrize('provider', ['local', pytest.param('layerfs', marks=pytest.mark.layerfs_live)])
async def test_project_api_has_one_authority_and_does_not_resume_compute(
    tmp_path, artifact_store, monkeypatch, provider
):
    if provider == 'layerfs' and os.getenv('LANGBOT_BOX_LAYERFS_TEST') != '1':
        pytest.skip('requires LayerFS 2.0.1')
    if provider == 'local' and os.getenv('LANGBOT_TEST_WORKSPACE_CHECKPOINT') != '1':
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
    config = ap.instance_config.data['box'] = {
        'enabled': True,
        'backend': 'docker',
        'assistant_workspace_checkpoints': True,
        'workspace_storage': {'provider': provider},
        'local': {'image': 'python:3.12-alpine', 'workspace_quota_mb': 64, 'profile': 'offline'},
    }
    ap.application_api = api = ApplicationAPI(ap, operations=operations())

    async def operation(action, **params):
        return await api.execute('assistant.sandbox.versions', context, {'action': action, **params})

    async with endpoint(tmp_path / 'rpc', context, config=config) as client:
        ap.box_service = service = BoxService(ap, client=client)
        service._available = True
        viewer = replace(
            context, workspace=replace(context.workspace, role='viewer', permissions=permissions_for_role('viewer'))
        )
        with pytest.raises(ApplicationAPIException) as exc:
            await api.execute('assistant.sandbox.versions', viewer, {'action': 'list'})
        assert exc.value.error.status_code == 403
        if provider == 'local':
            async with service.assistant.turn():
                async with service.assistant._opened(context) as query:
                    assert (await service.execute_tool({'command': 'echo hello > /workspace/start'}, query))['ok']
            await api.execute('assistant.sandbox.checkpoint', context, {})
        else:
            # A fresh Runtime has no store. Restore must never create a new, empty project.
            for action in ('restore', 'checkpoint'):
                with pytest.raises(ApplicationAPIException) as error:
                    await api.execute('assistant.sandbox.' + action, context, {})
                assert 'portable checkpoints' in str(error.value)
            assert not (await service.assistant.describe(context)).get('exists')
        create_session = client.create_session
        monkeypatch.setattr(client, 'create_session', AsyncMock(side_effect=AssertionError('unexpected sandbox')))
        state = await operation('list')
        assert {'search', 'edit', 'read', 'files', 'write', 'diff', 'fork'} <= set(state['actions'])
        version = state['branches']['main']
        fork = await operation('fork', branch='before', version=version, expected_revision=state['revision'])
        data = base64.b64encode(b'first\nsecond').decode()
        await service.assistant._set_last_used(context.workspace_uuid, dt.datetime.now(dt.UTC) - dt.timedelta(days=60))
        written = await operation('write', expected_revision=fork['revision'], path='note', content_base64=data)
        assert await service.assistant.last_used(context.workspace_uuid) > dt.datetime.now(dt.UTC) - dt.timedelta(
            minutes=5
        )
        with pytest.raises(ApplicationAPIException):
            await operation('write', expected_revision=fork['revision'], path='note', content_base64=data)
        assert (await operation('search', version=written['branches']['main'], path='note', text='second'))[
            'lines'
        ] == [2]
        with pytest.raises(ApplicationAPIException):
            await operation(
                'edit', expected_revision=written['revision'], path='note', text='missing', replacement='bug'
            )
        await operation('edit', expected_revision=written['revision'], path='note', text='second', replacement='done')
        fresh = await operation('list')
        assert fresh['branches']['before'] == version
        changes = await operation('diff', version=version)
        assert changes['entries'] == [{'path': 'note', 'change': 'added'}]
        item = await operation('read', version=fresh['branches']['main'], path='note')
        assert base64.b64decode(item['content_base64']) == b'first\ndone'
        assert (await client.get_status(service.action_context(context)))['capacity']['used'] == 0
        if provider == 'layerfs':
            assert (await WorkspaceCheckpoints(ap).current(context))[0] is None
            with pytest.raises(ApplicationAPIException):
                await operation('load', roots=[], expected_revision=fresh['revision'])
            with pytest.raises(ApplicationAPIException):
                await api.execute('assistant.sandbox.restore', context, {})
            assert (await operation('list'))['revision'] == fresh['revision']
        else:
            with pytest.raises(ApplicationAPIException):
                await operation('merge', branch='before', expected_revision=fresh['revision'])
        client.create_session.assert_not_awaited()
        if provider == 'local' or os.getenv('LANGBOT_BOX_LAYERFS_DOCKER') == '1':
            monkeypatch.setattr(client, 'create_session', create_session)
            async with service.assistant.turn():
                async with service.assistant._opened(context) as query:
                    result = await service.execute_tool(
                        {'command': 'cat /workspace/note && echo saved > /workspace/from-guest'}, query
                    )
                    assert result['ok'] and result['stdout'].strip() == 'first\ndone'
            if provider == 'local':
                await api.execute('assistant.sandbox.checkpoint', context, {})
            view = await operation('list')
            item = await operation('read', version=view['branches']['main'], path='from-guest')
            assert base64.b64decode(item['content_base64']) == b'saved\n'
        if provider == 'layerfs':
            # Wait for the idle host to exit before pytest can remove its private home.
            reset = await api.execute('assistant.sandbox.reset', context, {})
            assert not reset['exists']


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
            return 'writer', {'awake': False, 'exists': True, 'atomic_checkout': True, 'limit': 65536}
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
