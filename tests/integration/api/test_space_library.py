"""Workspace owner and prompt library routes with an in-process Space peer."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from quart import Quart

from langbot.pkg.api.http.controller.groups.space_share import SpaceShareRouterGroup
from tests.integration.api.test_workspaces import (
    _auth,
    new_workspace_api as new_workspace_api,
    workspace_api as workspace_api,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
ROOT = '/api/v1/space-share'
MARKET = '/api/v1/marketplace'


@pytest.fixture
async def library(workspace_api):  # noqa: F811
    ap, _, _, owner = workspace_api
    space = ap.space_service = SimpleNamespace(
        get_valid_access_token=AsyncMock(return_value=None), space_api=AsyncMock()
    )
    app = Quart(__name__)
    await SpaceShareRouterGroup(ap, app).initialize()
    client = app.test_client()

    async def request(path, method='GET', *, status=200):
        response = await client.open(ROOT + path, method=method, headers=_auth(owner))
        assert response.status_code == status
        payload = await response.get_json()
        if status == 200:
            assert payload['code'] == 0
            return payload['data']
        assert payload['code'] == -1

    return space, request


async def test_favorites_relay_only_the_selected_prompt_and_reflect_removal(library):
    space, request = library
    path = '/prompts/favorites/parcel/dispatch'
    await request(path, 'PUT', status=400)
    space.space_api.assert_not_awaited()
    space.get_valid_access_token.return_value = 'local-library'
    space.space_api.side_effect = [
        {'favorited': True, 'favorite_count': 2},
        {'prompt_ids': ['dispatch', 'collection'], 'prompts': []},
        {'favorited': False, 'favorite_count': 1},
        {'prompt_ids': ['collection'], 'prompts': []},
    ]
    assert await request(path, 'PUT') == {'favorited': True, 'favorite_count': 2}
    assert (await request('/prompts/favorites?kind=chat'))['prompt_ids'] == ['dispatch', 'collection']
    assert await request(path, 'DELETE') == {'favorited': False, 'favorite_count': 1}
    assert (await request('/prompts/favorites?kind=chat'))['prompt_ids'] == ['collection']
    target = MARKET + '/prompts/parcel/dispatch/favorite'
    listing = call('GET', MARKET + '/prompts/favorites', access_token='local-library', params={'kind': 'chat'})
    assert space.space_api.await_args_list == [
        call('PUT', target, access_token='local-library'),
        listing,
        call('DELETE', target, access_token='local-library'),
        listing,
    ]


async def test_submissions_distinguish_an_unbound_workspace_from_an_empty_review_queue(library):
    space, request = library
    assert await request('/submissions') == {'available': False, 'submissions': []}
    space.space_api.assert_not_awaited()
    space.get_valid_access_token.return_value = 'local-inbox'
    space.space_api.return_value = {'submissions': []}
    assert await request('/submissions') == {'available': True, 'submissions': []}
    space.space_api.assert_awaited_once_with('GET', MARKET + '/content-submissions/mine', access_token='local-inbox')
    pending = [{'id': 'dispatch', 'status': 'pending', 'item_type': 'prompt'}]
    space.space_api.return_value = {'submissions': pending}
    assert await request('/submissions') == {'available': True, 'submissions': pending}
