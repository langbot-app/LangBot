"""Space contracts at the HTTP boundary, with real account and catalog persistence."""

from collections import OrderedDict
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
import sqlalchemy as sa
from aiohttp import test_utils, web
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.core import app as app  # Load the service in the normal Core startup order.
from langbot.pkg.api.http.service import space
from langbot.pkg.entity.persistence.model import LLMModel, ModelProvider
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.utils import constants, httpclient


ACCOUNT = 'member@example.invalid'
OTHER = 'other@example.invalid'
CALLBACK = 'https://client.example.invalid/return?a=1&b=2'
BEST = dict(uuid='upstream', model_id='best', category='chat', provider='catalog', status='active')
NEXT = dict(BEST, uuid='second', model_id='fallback')
CONTEXT = SimpleNamespace(
    instance_uuid='instance', workspace_uuid='selected', placement_generation=7, principal=None, entitlement_revision=0
)


class Peer:
    """A loopback Space endpoint. Keep request evidence independent of the client's call signature."""

    def __init__(self):
        self.replies = {}
        self.requests = []

    def reply(self, path, data=None, *, error=None, status=200):
        self.replies['/api/v1/' + path] = (status, {'code': 1 if error else 0, 'msg': error, 'data': data})

    async def handle(self, request):
        self.requests.append(
            SimpleNamespace(
                path=request.path,
                method=request.method,
                query=dict(request.query),
                body=await request.json() if request.can_read_body else None,
                authorization=request.headers.get('Authorization'),
            )
        )
        if request.path not in self.replies:
            raise web.HTTPNotFound()
        status, payload = self.replies[request.path]
        if status != 200:
            return web.Response(status=status, text=payload['msg'])
        if callable(payload['data']):
            payload = dict(payload, data=payload['data'](request))
        return web.json_response(payload)


@pytest.fixture
def peer():
    return Peer()


@pytest.fixture
async def service(peer, monkeypatch):
    api = web.Application()
    api.router.add_route('*', '/{path:.*}', peer.handle)
    async with test_utils.TestServer(api, host='127.0.0.1') as server, aiohttp.ClientSession() as client:
        monkeypatch.setattr(httpclient, 'get_session', lambda: client)
        monkeypatch.setattr(constants, 'instance_id', 'instance')
        config = {'space': {'url': str(server.make_url('')).rstrip('/')}}
        application = SimpleNamespace(instance_config=SimpleNamespace(data=config))
        engine = create_async_engine('sqlite+aiosqlite://')
        db = application.persistence_mgr = PersistenceManager(application)
        db.db = SimpleNamespace(get_engine=lambda: engine)
        try:
            async with engine.begin() as conn:
                for entity in (User, ModelProvider, LLMModel):
                    await conn.run_sync(entity.__table__.create)
            yield space.SpaceService(application)
        finally:
            await engine.dispose()


async def account(service, email=ACCOUNT, *, kind='space', access='current', refresh=None, expires=None):
    await service.ap.persistence_mgr.execute_async(
        sa.insert(User).values(
            user=email,
            normalized_email=email,
            password='',
            account_type=kind,
            space_access_token=access,
            space_refresh_token=refresh,
            space_access_token_expires_at=expires,
        )
    )


def test_authorize_url_preserves_redirect_and_optional_state():
    config = {}
    service = space.SpaceService(SimpleNamespace(instance_config=SimpleNamespace(data=config)))
    url = urlsplit(service.get_oauth_authorize_url(CALLBACK))
    assert url._replace(query='').geturl() == 'https://space.langbot.app/auth/authorize'
    assert parse_qs(url.query) == {'redirect_uri': [CALLBACK], 'code_contract': ['redirect-v1']}

    custom = 'https://custom.example.invalid/authorize'
    config['space'] = {'oauth_authorize_url': custom}
    customized = space.SpaceService(SimpleNamespace(instance_config=SimpleNamespace(data=config)))
    url = urlsplit(customized.get_oauth_authorize_url(CALLBACK, state='a+b&c'))
    assert url._replace(query='').geturl() == custom
    assert parse_qs(url.query) == {'redirect_uri': [CALLBACK], 'code_contract': ['redirect-v1'], 'state': ['a+b&c']}


@pytest.mark.parametrize('workspaces', [[], ['selected']])
async def test_oauth_exchange_sends_explicit_workspace_binding(service, peer, workspaces):
    peer.reply('accounts/oauth/token', {'access_token': 'issued'})
    created = {key: 1700000000 for key in workspaces}
    result = await service.exchange_oauth_code('fixture', workspaces or None, created or None, redirect_uri=CALLBACK)
    assert result == {'access_token': 'issued'}
    (request,) = peer.requests
    assert request.method == 'POST'
    assert request.body == {
        'code': 'fixture',
        'redirect_uri': CALLBACK,
        'instance_id': 'instance',
        'workspace_uuids': workspaces,
        'workspace_created_ats': created,
    }


@pytest.mark.parametrize(
    'method, args, endpoint, status',
    [
        ('exchange_oauth_code', ('fixture',), 'accounts/oauth/token', 200),
        ('refresh_token', ('fixture',), 'accounts/token/refresh', 200),
        ('refresh_token', ('fixture',), 'accounts/token/refresh', 503),
        ('get_user_info_raw', ('fixture',), 'accounts/me', 200),
        ('get_models', (), 'models', 200),
    ],
)
async def test_api_and_http_failures_preserve_the_space_message(service, peer, method, args, endpoint, status):
    peer.reply(endpoint, error='catalog unavailable', status=status)
    with pytest.raises(ValueError, match='catalog unavailable'):
        await getattr(service, method)(*args)


async def test_unavailable_accounts_skip_profile_and_credit_requests(service, peer):
    await account(service, kind='local')
    await account(service, OTHER, access=None)
    await account(service, 'expired@example.invalid', expires=datetime.now() - timedelta(minutes=1))
    for email in (ACCOUNT, OTHER, 'expired@example.invalid', 'missing@example.invalid'):
        assert await service.get_valid_access_token(email) is None
        assert await service.get_user_info(email) is None
        assert await service.get_credits(email) is None
    assert not peer.requests


async def test_refresh_before_expiry_persists_for_only_the_requested_account(service, peer):
    await account(service, OTHER, access='other', expires=datetime.now() + timedelta(hours=1))
    await account(service, refresh='renew', expires=datetime.now() + timedelta(seconds=30))
    peer.reply('accounts/token/refresh', {'access_token': 'renewed', 'expires_in': 3600})
    peer.reply('accounts/me', {'email': ACCOUNT, 'credits': 150})
    assert await service.get_user_info(ACCOUNT) == {'email': ACCOUNT, 'credits': 150}

    reopened = space.SpaceService(service.ap)
    assert await reopened.get_valid_access_token(ACCOUNT) == 'renewed'
    assert await reopened.get_valid_access_token(OTHER) == 'other'
    assert len(peer.requests) == 2
    renewed, profile = peer.requests
    assert (renewed.method, renewed.body) == ('POST', {'refresh_token': 'renew'})
    assert (profile.method, profile.authorization) == ('GET', 'Bearer renewed')


async def test_credits_are_cached_per_account_with_forced_and_expired_refresh(service, peer, monkeypatch):
    now = 1000
    monkeypatch.setattr(space, 'time', SimpleNamespace(time=lambda: now))
    await account(service)
    await account(service, OTHER, access='other')
    peer.reply('accounts/me', {'credits': 0})
    assert await service.get_credits(ACCOUNT) == 0
    peer.reply('accounts/me', {'credits': 10})
    assert await service.get_credits(OTHER) == 10
    assert peer.requests[-1].authorization == 'Bearer other'
    now += 30
    assert await service.get_credits(ACCOUNT) == 0
    assert len(peer.requests) == 2
    peer.reply('accounts/me', {'credits': 25})
    assert await service.get_credits(ACCOUNT, force_refresh=True) == 25
    now += 35
    peer.reply('accounts/me', {'credits': 30})
    assert await service.get_credits(OTHER) == 30
    assert await service.get_credits(ACCOUNT) == 25
    now += 60
    peer.reply('accounts/me', error='offline', status=503)
    assert await service.get_credits(ACCOUNT) == 25
    assert len(peer.requests) == 5


async def test_cached_credit_lookup_does_not_scan_all_users():
    # Performance regression. Count visited keys without depending on wall-clock speed.
    class BoundedCache(OrderedDict):
        def __iter__(self):
            for index, key in enumerate(super().__iter__()):
                assert index < 2, 'scanned unrelated accounts on a cache hit'
                yield key

    service = space.SpaceService(SimpleNamespace())
    now = space.time.time()
    service._credits_cache = BoundedCache((f'user-{i}', (i, now)) for i in range(512))
    assert await service.get_credits('user-511') == 511


async def test_public_catalog_uses_the_full_page_and_preserves_categories(service, peer):
    catalog = [dict(BEST, uuid=f'id-{i}', model_id=f'chat-{i}') for i in range(12)]
    catalog.append(dict(NEXT, category='rerank'))

    def page(request):
        return {'models': catalog[: int(request.query.get('page_size', '10'))]}

    peer.reply('models', page)
    models = await service.get_models()
    assert [(model.model_id, model.category) for model in models] == [
        (item['model_id'], item['category']) for item in catalog
    ]
    assert peer.requests[0].method == 'GET'


@pytest.mark.parametrize('shape', ['direct', 'models', 'availability', 'legacy'])
async def test_ranked_selection_preserves_order_and_probe_metadata(service, peer, shape):
    listed = '2026-09-09T19:00:00.000929Z'
    models = [dict(BEST, listed_at=listed), NEXT]
    probe = {'up': True, 'last_probed_at': '2026-09-11T12:01:18Z', 'latency_ms': 10, 'http_code': 200}
    data = {
        'direct': models,
        'models': {'models': models},
        'availability': [{'model': model, 'availability': probe} for model in models],
        'legacy': [{'model': model, **probe} for model in models],
    }[shape]
    peer.reply('models/selection', data)
    first, second = await service.get_model_selection('chat')
    assert (first.uuid, second.uuid) == ('upstream', 'second')
    assert (first.listed_at, second.listed_at) == (listed, None)
    if shape in ('availability', 'legacy'):
        health = first.availability
        assert health.up is True
        assert health.last_probed_at == probe['last_probed_at']
        assert (health.latency_ms, health.http_code) == (10, 200)
    assert peer.requests[0].query == {'category': 'chat'}


async def test_unfiltered_selection_preserves_prices_and_unknown_health(service, peer):
    model = dict(BEST, category='embedding', input_credits=20, output_credits=40)
    peer.reply('models/selection', {'models': [{'model': model, 'availability': {'up': None}}]})
    (selected,) = await service.get_model_selection()
    assert (selected.category, selected.input_credits, selected.output_credits) == ('embedding', 20, 40)
    assert selected.availability.up is None
    assert not peer.requests[0].query


async def add_model(service, workspace, uuid, name, requester='space-chat-completions'):
    db = service.ap.persistence_mgr
    provider = f'provider-{uuid}'
    await db.execute_async(
        sa.insert(ModelProvider).values(
            uuid=provider,
            workspace_uuid=workspace,
            name=provider,
            requester=requester,
            base_url='https://unused.invalid',
        )
    )
    await db.execute_async(
        sa.insert(LLMModel).values(uuid=uuid, workspace_uuid=workspace, name=name, provider_uuid=provider)
    )


async def test_recommendation_refreshes_the_selected_workspace_once_and_keeps_the_first_choice(service, peer):
    await add_model(service, 'other', 'foreign', 'best')
    await add_model(service, 'selected', 'custom', 'best', requester='custom')
    await add_model(service, 'selected', 'second', 'fallback')
    peer.reply('models/selection', [BEST, NEXT])
    refreshes = []

    async def synchronize(context):
        refreshes.append((context.instance_uuid, context.workspace_uuid, context.placement_generation))
        await add_model(service, context.workspace_uuid, 'local', 'best')

    service.ap.model_mgr = SimpleNamespace(sync_new_models_from_space=synchronize)
    result = await service.get_recommended_chat_model(CONTEXT)
    assert result == {'uuid': 'local', 'name': 'best'}
    assert refreshes == [('instance', 'selected', 7)]
    assert peer.requests[0].query == {'category': 'chat'}


@pytest.mark.parametrize('status', [200, 503])
async def test_assistant_uses_dedicated_recommendation_without_chat_fallback(service, peer, status):
    await add_model(service, 'selected', 'upstream', 'local-alias')
    peer.reply('models/assistant/recommendation', {'model': BEST}, status=status)
    if status == 200:
        result = await service.get_recommended_assistant_model(CONTEXT)
        assert result == {'uuid': 'upstream', 'name': 'local-alias'}
    else:
        with pytest.raises(ValueError, match='No recommended assistant model'):
            await service.get_recommended_assistant_model(CONTEXT)
    assert [request.path for request in peer.requests] == ['/api/v1/models/assistant/recommendation']
