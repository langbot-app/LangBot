"""Admission and capability contracts for the self-hosted stateless Skill entry."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langbot_plugin.box.errors import BoxAdmissionError, BoxValidationError
from langbot_plugin.box.models import BoxNetworkMode

from langbot.pkg.box.service import BoxService, WorkspaceSandboxSelection
from tests.unit_tests.box.test_box_service import _CONTEXT, make_app


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', ['cpus', 'memory_mb', 'pids_limit', 'available', 'supports_required_cgroups'])
async def test_lightweight_backend_requires_every_limit(missing):
    revision = 'sha256:' + 'a' * 64
    limits = {'config': {'max_sessions': 1, 'memory_mb': 128}, 'revision': 'test'}
    selected = WorkspaceSandboxSelection('docker', 'none', None, None, limits, {'order': revision})
    candidate = {
        'name': 'nsjail',
        'supports_required_cgroups': True,
        'available': True,
        'limit_capabilities': {'cpus': True, 'memory_mb': True, 'pids_limit': True},
    }
    if missing in ('available', 'supports_required_cgroups'):
        candidate[missing] = False
    else:
        candidate['limit_capabilities'][missing] = False
    service = object.__new__(BoxService)
    service._cloud_managed = False
    service.ap = SimpleNamespace(
        skill_repository=SimpleNamespace(get_skill=AsyncMock(return_value={'revision': revision}))
    )
    service._validated_execution_context = AsyncMock(return_value=object())
    service.resolve_workspace_selection = AsyncMock(return_value=selected)
    service.client = SimpleNamespace(get_backends=AsyncMock(return_value=[candidate]))
    service.prepare_skill_artifact = AsyncMock(return_value={'mount_path': '/workspace/.artifacts/' + 'a' * 64})
    service.execute_in_context = AsyncMock(
        return_value=SimpleNamespace(ok=True, backend_name='docker', stdout='ok', duration_ms=1)
    )
    result = await service.execute_stateless_skill(object(), 'order', {}, workspace_default=False)
    assert result['backend'] == 'docker'
    call = service.execute_in_context.await_args
    assert call.kwargs['selected_limits'] == limits
    assert call.args[1]['network'] == 'off'
    assert 'session_id' not in call.args[1]
    assert call.kwargs['ephemeral']
    assert call.kwargs['_skill_mounts'] == [{'content_digest': revision}]

    service._cloud_managed = True
    with pytest.raises(BoxAdmissionError):
        await service.execute_stateless_skill(object(), 'order', {}, workspace_default=False)
    service._cloud_managed = False
    service.ap.skill_repository.get_skill.return_value = {'revision': 'sha256:' + 'b' * 64}
    with pytest.raises(BoxValidationError):
        await service.execute_stateless_skill(object(), 'order', {}, workspace_default=True)
    assert service.execute_in_context.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('change,error', [('grant', BoxAdmissionError), ('revision', BoxValidationError)])
async def test_change_during_artifact_preparation_prevents_execution(change, error):
    revision = 'sha256:' + 'b' * 64
    allowed = WorkspaceSandboxSelection('docker', 'none', None, None, {}, {'order': revision})
    revoked = WorkspaceSandboxSelection('docker', 'none', None, None, {}, {})
    service = object.__new__(BoxService)
    service._cloud_managed = False
    service.ap = SimpleNamespace(
        skill_repository=SimpleNamespace(get_skill=AsyncMock(return_value={'revision': revision}))
    )
    service._validated_execution_context = AsyncMock(return_value=object())
    service.resolve_workspace_selection = AsyncMock(return_value=allowed)

    async def revoke_at_prepare(*args):
        if change == 'grant':
            service.resolve_workspace_selection.return_value = revoked
        else:
            service.ap.skill_repository.get_skill.return_value = {'revision': 'sha256:' + 'c' * 64}
        return {'mount_path': '/workspace/.artifacts/' + 'b' * 64}

    service.prepare_skill_artifact = revoke_at_prepare
    service.execute_in_context = AsyncMock()
    with pytest.raises(error, match='changed during preparation'):
        await service.execute_stateless_skill(object(), 'order', {}, workspace_default=True)
    service.execute_in_context.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_nsjail_refuses_grant_before_persisting(monkeypatch):
    service = BoxService(make_app(Mock()), client=Mock())
    revision = 'sha256:' + 'b' * 64
    service.ap.skill_repository = SimpleNamespace(get_skill=AsyncMock(return_value={'revision': revision}))
    service.get_workspace_backend_settings = AsyncMock(
        return_value={'backends': [{'name': 'docker', 'available': True}]}
    )
    persist = AsyncMock()
    monkeypatch.setattr('langbot.pkg.box.settings.set_backend', persist)
    with pytest.raises(BoxValidationError, match='available nsjail'):
        await service.set_workspace_backend(_CONTEXT, 'docker', nsjail_skill_revisions={'order': revision})
    persist.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('network', BoxNetworkMode.ON), ('read_only_rootfs', False)])
async def test_locked_profile_cannot_weaken_stateless_execution(field, value):
    service = BoxService(make_app(Mock()), client=Mock())
    service._available = True
    service.profile = service.profile.model_copy(update={field: value, 'locked': frozenset({field})})
    with pytest.raises(BoxValidationError, match='offline read-only'):
        await service.execute_in_context(
            _CONTEXT,
            {'cmd': 'true', 'network': 'off', 'read_only_rootfs': True},
            selected_backend='docker',
            selected_limits={},
            ephemeral=True,
            _skill_mounts=[{'content_digest': 'sha256:' + 'a' * 64}],
        )
    service.client.execute.assert_not_called()
