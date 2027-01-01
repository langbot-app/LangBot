"""Characterize Box runner and service context and lease boundaries."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot_plugin.box.errors import BoxAdmissionError, BoxError, BoxValidationError

from langbot.pkg.agent.runner.errors import RunValidationError
from langbot.pkg.api.context import ExecutionContext, PrincipalType
from langbot.pkg.agent.runner.run_context import RunContext
from langbot.pkg.agent.runner.output_files import run_artifact_context
from langbot.pkg.box.binding import binding_for
from langbot.pkg.box.runner import RunnerBoxService
from langbot.pkg.box.service import BoxService
from tests.utils.box import bind_run, make_binding, make_app


_CONTEXT = ExecutionContext(instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1)


@pytest.mark.parametrize(
    ('instance_uuid', 'placement_generation', 'message'),
    [('', 1, 'explicit instance UUID'), ('instance-a', 0, 'positive placement generation')],
)
def test_box_service_rejects_incomplete_execution_context(instance_uuid, placement_generation, message):
    context = object.__new__(ExecutionContext)
    object.__setattr__(context, 'workspace_uuid', 'workspace-a')
    object.__setattr__(context, 'instance_uuid', instance_uuid)
    object.__setattr__(context, 'placement_generation', placement_generation)
    with pytest.raises(BoxValidationError, match=message):
        BoxService._execution_context(context)


def test_runner_binding_and_artifact_context_fail_closed_without_trusted_state():
    with pytest.raises(BoxValidationError, match='bind a Box'):
        binding_for(SimpleNamespace())

    query = SimpleNamespace(_run_context=bind_run(RunContext(), make_binding('run-a', 'box-a', {}, 'run-a')))
    with pytest.raises(RunValidationError, match='trusted execution context'):
        run_artifact_context(query)

    query._execution_context = _CONTEXT
    owner = run_artifact_context(query)
    assert owner.workspace_uuid == 'workspace-a'
    assert owner.trigger_principal.principal_type is PrincipalType.PROCESSOR
    assert owner.trigger_principal.run_id == 'run-a'


def test_runner_binding_rejects_closed_run_and_allows_explicit_cleanup_access():
    binding = make_binding('run-a', 'box-a', {}, 'run-a')
    query = SimpleNamespace(_run_context=bind_run(RunContext(), binding))
    query._run_context.close()
    with pytest.raises(BoxValidationError, match='access has ended'):
        binding_for(query)
    assert binding_for(query, allow_closed=True) is binding


@pytest.mark.asyncio
async def test_box_service_fences_wrong_instance_and_stale_placement():
    app = make_app(Mock())
    service = BoxService(app, client=Mock())
    app.workspace_service.get_execution_binding.return_value = SimpleNamespace(
        instance_uuid='instance-other', workspace_uuid='workspace-a', placement_generation=1
    )
    with pytest.raises(BoxValidationError, match='another LangBot instance'):
        await service.require_workspace_sandbox(_CONTEXT)

    app.workspace_service.get_execution_binding.return_value = SimpleNamespace(
        instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=2
    )
    with pytest.raises(BoxValidationError, match='stale Workspace placement'):
        await service.require_workspace_sandbox(_CONTEXT)


@pytest.mark.asyncio
async def test_box_service_validates_context_before_unavailable_error():
    app = make_app(Mock())
    service = BoxService(app, client=Mock())
    service._available = False
    app.workspace_service.get_execution_binding.return_value = SimpleNamespace(
        instance_uuid='instance-a', workspace_uuid='workspace-a', placement_generation=1
    )

    with pytest.raises(BoxError, match='not available'):
        await service.require_workspace_sandbox(_CONTEXT)


@pytest.mark.asyncio
async def test_cloud_box_service_requires_admission_and_passes_context_to_admission():
    app = make_app(Mock())
    service = BoxService(app, client=Mock())
    service._cloud_managed = True
    service._available = True
    service._admission = None

    with pytest.raises(BoxAdmissionError, match='admission is unavailable'):
        await service.require_workspace_sandbox(_CONTEXT)

    service.resolve_workspace_selection = AsyncMock(
        return_value=SimpleNamespace(backend='opensandbox', credential_source='none')
    )
    admission = SimpleNamespace(require=AsyncMock())
    service._admission = admission
    assert await service.require_workspace_sandbox(_CONTEXT) == _CONTEXT
    admission.require.assert_awaited_once_with(_CONTEXT, backend='opensandbox', credential_source='none')


@pytest.mark.asyncio
async def test_runner_box_sessions_delegates_validated_workspace_context():
    client = SimpleNamespace(get_sessions=AsyncMock(return_value=[{'session_id': 'box-a'}]))
    box = SimpleNamespace(
        require_workspace_sandbox=AsyncMock(return_value=_CONTEXT),
        client=client,
        managed_admission_required=False,
        action_context=lambda context: context,
    )
    result = await RunnerBoxService(box).sessions(_CONTEXT)

    assert result == [{'session_id': 'box-a'}]
    box.require_workspace_sandbox.assert_awaited_once_with(_CONTEXT)
    client.get_sessions.assert_awaited_once_with(action_context=_CONTEXT)
