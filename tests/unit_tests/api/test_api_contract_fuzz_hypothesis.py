"""Bounded HTTP boundary fuzzing; service stand-ins never validate request bodies."""

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import quote, urlsplit
from weakref import WeakKeyDictionary

import pytest
import quart
from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings

from langbot.pkg.api.http.controller.groups.knowledge.base import KnowledgeBaseRouterGroup
from langbot.pkg.api.http.controller.groups.pipelines.pipelines import PipelinesRouterGroup
from langbot.pkg.api.http.controller.groups.platform.bots import BotsRouterGroup
from langbot.pkg.api.http.controller.groups.provider.models import LLMModelsRouterGroup
from langbot.pkg.api.http.controller.groups.user import UserRouterGroup
from langbot.pkg.api.http.controller.groups.workspaces import WorkspacesRouterGroup
from langbot.pkg.api.http.controller.main import BoundedJSONRequest
from langbot.pkg.workspace.errors import WorkspaceNotFoundError

WORKSPACE = '11111111-1111-4111-8111-111111111111'
SECRET = 'protected-resource-sentinel'
_CLIENTS = WeakKeyDictionary()
ROOTS = ('pipelines', 'platform/bots', 'knowledge/bases', 'provider/models/llm', 'workspaces')
WRITES = tuple(('POST', f'/api/v1/{root}') for root in ROOTS[:-1]) + (
    ('POST', '/api/v1/user/auth'),
    ('PUT', '/api/v1/workspaces/current/language'),
)
FUZZ = scaled_settings(max_examples=20, deadline=None, derandomize=True)
TEXT = st.text(alphabet=st.characters(blacklist_categories=('Cs',)), max_size=96)
# All generated bodies are invalid JSON or valid JSON with a non-object root.
BODY = st.one_of(
    st.sampled_from([b'', b'{', b'{"x":', b'\xff', b'null', b'[]', b'false', b'0', b'"' + b'x' * 65536 + b'"']),
    TEXT.map(lambda value: json.dumps(value).encode()),
    st.binary(max_size=64).map(lambda value: b'{"truncated":' + value + b'\xff'),
)


async def make_client():
    """Mount production groups; only identity/directory/storage services are replaced."""
    loop = asyncio.get_running_loop()
    if loop in _CLIENTS:
        client, protected = _CLIENTS[loop]
        protected.reset_mock()
        return client, protected
    account = SimpleNamespace(uuid='account-a', user='a@example.test')

    async def authenticate(token):
        if token != 'valid-token':
            raise ValueError('Invalid credentials')
        return account

    async def resolve(account_uuid, selector):
        assert account_uuid == account.uuid
        if selector not in (None, WORKSPACE):
            raise WorkspaceNotFoundError()
        return SimpleNamespace(
            workspace=SimpleNamespace(uuid=WORKSPACE),
            execution=SimpleNamespace(instance_uuid='instance-a', placement_generation=1),
            membership=SimpleNamespace(uuid='member-a', role='owner', projection_revision=1),
        )

    protected = AsyncMock(return_value=SECRET)
    workspace_lookup = AsyncMock(
        return_value=SimpleNamespace(
            uuid=WORKSPACE,
            instance_uuid='instance-a',
            name=SECRET,
            slug='a',
            type='personal',
            status='active',
            source='local',
        )
    )
    ap = SimpleNamespace(
        logger=Mock(),
        deployment=SimpleNamespace(mode='oss', multi_workspace_enabled=False),
        user_service=SimpleNamespace(
            get_authenticated_account=authenticate, is_initialized=AsyncMock(return_value=False)
        ),
        apikey_service=SimpleNamespace(authenticate_api_key=AsyncMock(side_effect=ValueError('Invalid API key'))),
        workspace_collaboration_service=SimpleNamespace(resolve_account_workspace=resolve),
        workspace_service=SimpleNamespace(get_workspace=workspace_lookup),
        pipeline_service=SimpleNamespace(get_pipeline=protected, create_pipeline=protected),
        bot_service=SimpleNamespace(get_runtime_bot_info=protected, create_bot=protected),
        knowledge_service=SimpleNamespace(get_knowledge_base=protected, create_knowledge_base=protected),
        llm_model_service=SimpleNamespace(get_llm_model=protected, create_llm_model=protected),
    )
    app = quart.Quart(__name__)
    app.request_class = BoundedJSONRequest
    for cls in (
        UserRouterGroup,
        PipelinesRouterGroup,
        BotsRouterGroup,
        KnowledgeBaseRouterGroup,
        LLMModelsRouterGroup,
        WorkspacesRouterGroup,
    ):
        await cls(ap, app).initialize()
    protected.attach_mock(workspace_lookup, 'workspace_lookup')
    _CLIENTS[loop] = (app.test_client(), protected)
    return _CLIENTS[loop]


async def assert_clean(response, statuses):
    body = await response.get_data(as_text=True)
    assert response.status_code in statuses, (response.status_code, body)
    assert SECRET not in body
    assert 'Traceback (most recent call last)' not in body
    assert not re.search(r'File ["\']|/site-packages/|/src/langbot/|/home/|/Users/|[A-Z]:\\', body)


@pytest.mark.parametrize(('method', 'path'), WRITES)
@FUZZ
@given(body=BODY, content_type=st.sampled_from(['application/json', 'text/plain', 'application/octet-stream']))
@example(body=b'null', content_type='application/json')
@example(body=b'"' + b'x' * 65536 + b'"', content_type='application/json')
async def test_malformed_body_is_clean_client_error(method, path, body, content_type):
    client, protected = await make_client()
    response = await client.open(
        path,
        method=method,
        data=body,
        headers={'Authorization': 'Bearer valid-token', 'Content-Type': content_type},
    )
    await assert_clean(response, range(400, 500))
    assert not protected.mock_calls


@pytest.mark.parametrize('root', ROOTS + ('user/check-token',))
@FUZZ
@given(header=st.one_of(st.none(), TEXT.filter(lambda value: '\r' not in value and '\n' not in value)))
@example(header='Bearer')
@example(header='Bearer a.b.c')
@example(header='Basic valid-token')
async def test_invalid_auth_cannot_reach_protected_services(root, header):
    client, protected = await make_client()
    headers = {} if header is None else {'Authorization': header}
    response = await client.get(f'/api/v1/{root}', headers=headers)
    await assert_clean(response, {401, 403, 404})
    assert not protected.mock_calls


@pytest.mark.parametrize('root', ROOTS)
@FUZZ
@given(identifier=st.one_of(TEXT, st.uuids().map(str)))
@example(identifier='../../etc/passwd')
@example(identifier='\x00\u202e../')
@example(identifier='/0')
async def test_wrong_workspace_and_crafted_paths_are_isolated(root, identifier):
    client, protected = await make_client()
    # A valid token with a different Workspace must be denied before resource lookup.
    headers = {'Authorization': 'Bearer valid-token', 'X-Workspace-Id': '22222222-2222-4222-8222-222222222222'}
    response = await client.get(f'/api/v1/{root}/{quote(identifier, safe="")}', headers=headers)
    if response.status_code == 308:
        # Werkzeug merge_slashes normalizes encoded leading slashes (e.g. '/0') with a 308 before routing.
        await assert_clean(response, {308})
        assert not protected.mock_calls
        location = response.headers.get('Location')
        assert location
        parsed = urlsplit(location)
        target = parsed.path + (f'?{parsed.query}' if parsed.query else '')
        response = await client.get(target, headers=headers)
    await assert_clean(response, {401, 403, 404})
    assert not protected.mock_calls


@pytest.mark.parametrize('root', ROOTS)
async def test_authorized_detail_route_positive_control(root):
    client, protected = await make_client()
    response = await client.get(
        f'/api/v1/{root}/{WORKSPACE}',
        headers={'Authorization': 'Bearer valid-token', 'X-Workspace-Id': WORKSPACE},
    )
    assert response.status_code == 200, await response.get_data(as_text=True)
    assert SECRET in await response.get_data(as_text=True)
    assert len(protected.mock_calls) == 1


@FUZZ
@given(value=st.one_of(TEXT, st.lists(TEXT, max_size=3), st.dictionaries(TEXT, TEXT, max_size=3)))
async def test_language_field_types_return_client_error(value):
    client, protected = await make_client()
    response = await client.put(
        '/api/v1/workspaces/current/language',
        json={'language': value},
        headers={'Authorization': 'Bearer valid-token'},
    )
    await assert_clean(response, {400})
    assert not protected.mock_calls


@pytest.mark.parametrize('body', [b'null', b'{}', b'[]'])
async def test_uninitialized_account_rejects_invalid_bootstrap_shape(body):
    client, protected = await make_client()
    response = await client.post(
        '/api/v1/user/init',
        data=body,
        headers={'Content-Type': 'application/json'},
    )
    await assert_clean(response, {400})
    assert not protected.mock_calls


@FUZZ
@given(identifier=st.uuids().map(str).filter(lambda value: value != WORKSPACE))
async def test_workspace_resource_id_cannot_override_trusted_workspace(identifier):
    client, protected = await make_client()
    response = await client.get(
        f'/api/v1/workspaces/{identifier}',
        headers={'Authorization': 'Bearer valid-token', 'X-Workspace-Id': WORKSPACE},
    )
    await assert_clean(response, {403, 404})
    assert not protected.mock_calls
