import pytest

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.context import (
    ExecutionContext,
    PrincipalContext,
    PrincipalType,
    RequestContext,
    WorkspaceContext,
)
from langbot.pkg.api.http.service.tenant import require_workspace_uuid


@pytest.mark.parametrize(
    'context',
    [
        '  studio  ',
        ExecutionContext('instance', ' studio ', 1, trigger_principal=PrincipalContext(PrincipalType.SYSTEM)),
        WorkspaceContext(' studio ', None, 'owner', frozenset()),
        RequestContext(
            instance_uuid='instance',
            placement_generation=1,
            request_id='request',
            auth_type='account',
            principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='owner'),
            workspace=WorkspaceContext(' studio ', 'member', 'owner', frozenset()),
        ),
    ],
)
def test_workspace_selection_normalizes_each_supported_context(context):
    assert require_workspace_uuid(context) == 'studio'


@pytest.mark.parametrize('context', [None, object(), '', '  '])
def test_workspace_selection_requires_an_explicit_workspace(context):
    with pytest.raises(WorkspaceRequiredError):
        require_workspace_uuid(context)
