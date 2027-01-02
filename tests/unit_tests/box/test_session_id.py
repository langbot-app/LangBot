"""Core must preserve deployed session names across policy, binding and shared workflow steps."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError

from langbot.pkg.agent.runner.run_context import RunContext
from langbot.pkg.box.binding import BoxContext, BoxScope, SessionHandle
from langbot.pkg.box.policy import BoxPolicyManager, WorkspaceSandboxSelection
from langbot.pkg.box.runner import RunnerBoxService
from langbot.pkg.entity.shared_sandbox import SharedSandbox


_LIMITS = {'config': {'memory_mb': 256}, 'revision': 'rev1'}


@pytest.mark.parametrize(
    ('managed', 'backend', 'limits', 'revision', 'suffix'),
    [
        (False, None, {}, None, ''),
        (False, None, _LIMITS, None, '-limits-rev1'),
        (False, 'docker', {}, None, '-backend-docker'),
        (False, 'docker', _LIMITS, None, '-limits-rev1-backend-docker'),
        (False, 'e2b', _LIMITS, 'cfg1', '-limits-rev1-backend-e2b-cfg1'),
        (True, 'opensandbox', _LIMITS, None, ''),
    ],
)
def test_shared_session_id_is_stable_through_projection_and_pinning(managed, backend, limits, revision, suffix):
    box = SimpleNamespace(_cloud_managed=managed, apply_workspace_limits=BoxPolicyManager.apply_workspace_limits)
    policy = BoxPolicyManager(box)
    config = {'template': 'image'} if revision else None
    selected = WorkspaceSandboxSelection(backend, 'workspace' if config else 'none', revision, config, limits)
    shared = SharedSandbox.for_workflow('workspace', 'run')
    scope = BoxScope('workspace', 'instance', 1, 'workflow', shared.scope)
    payload = policy.workspace_backend_payload({'session_id': scope.logical_id()}, selected)
    assert payload['session_id'] == shared.scope + suffix
    assert policy.workspace_backend_payload(payload, selected)['session_id'] == payload['session_id']
    item = {**payload, 'session_generation': 'gen', 'backend_name': backend}
    handle = SessionHandle.from_session(scope, item)
    assert handle.matches_logical_id(shared.scope)
    assert not handle.matches_logical_id(shared.scope[:-1])
    assert shared.pin(item) == (handle.session_id, 'gen')
    with pytest.raises(BoxValidationError, match='scope'):
        shared.pin({**item, 'session_id': shared.scope + '-other'})
    with pytest.raises(BoxSessionNotFoundError):
        shared.pin({**item, 'session_generation': 'next'})


@pytest.mark.parametrize('session_id', ['runner-limits-rev10', 'runner-limits-rev10-backend-docker'])
async def test_bind_requires_the_complete_limit_revision(session_id):
    item = {'session_id': session_id, 'backend_name': 'docker', 'session_generation': 'gen'}
    box = SimpleNamespace(
        client=SimpleNamespace(get_session=AsyncMock(return_value=item)),
        managed_admission_required=False,
        require_workspace_sandbox=AsyncMock(return_value='workspace'),
        action_context=lambda context: context,
        apply_workspace_limits=BoxPolicyManager.apply_workspace_limits,
    )
    run = RunContext(run_id='run', box=BoxContext(backend='docker', e2b_config={}, limits=_LIMITS))
    with pytest.raises(BoxValidationError, match='workspace limits'):
        await RunnerBoxService(box).bind('workspace', run, 'run', session_id)
    assert run.box.binding is None
