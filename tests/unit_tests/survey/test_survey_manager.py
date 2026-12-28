"""SurveyManager against a real SQLite database and a mocked Space transport."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.entity.persistence.metadata import Metadata, WorkspaceMetadata
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.survey import manager as survey_module

pytestmark = pytest.mark.asyncio

FIRST = 'first_bot_response_success'
SURVEY = {'survey_id': 'survey-123', 'questions': []}


@pytest_asyncio.fixture
async def engine(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "survey.db"}')
    async with engine.begin() as conn:
        for table in (Metadata.__table__, WorkspaceMetadata.__table__):
            await conn.run_sync(table.create)
    yield engine
    await engine.dispose()


class Space:
    """Records requests and answers them like the Space survey endpoints."""

    def __init__(self, monkeypatch):
        self.requests: list[tuple[str, dict]] = []
        self.survey: dict | None = SURVEY
        self.status = 200
        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            'AsyncClient',
            lambda **kwargs: real_client(transport=httpx.MockTransport(self._handle), **kwargs),
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((str(request.url), json.loads(request.content)))
        return httpx.Response(self.status, json={'code': 0, 'data': {'survey': self.survey}})

    def events(self) -> list[tuple[str, str]]:
        return [(body['workspace_id'], body['event']) for url, body in self.requests if url.endswith('/pending')]


@pytest.fixture
def space(monkeypatch):
    return Space(monkeypatch)


async def make_manager(engine, *, mode=PersistenceMode.CLOUD_RUNTIME, space_config=None):
    persistence_mgr = PersistenceManager(object(), mode=mode)
    persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine, name='sqlite')
    ap = SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(
            data={'space': {'url': 'https://space.example/'} if space_config is None else space_config}
        ),
        persistence_mgr=persistence_mgr,
        workspace_service=SimpleNamespace(instance_uuid='instance-test'),
        user_service=SimpleNamespace(
            get_user_by_email=AsyncMock(
                return_value=SimpleNamespace(account_type='space', space_account_uuid='space-acc-1')
            )
        ),
        tasks=[],
    )
    ap.task_mgr = SimpleNamespace(create_task=lambda coro, **_kwargs: ap.tasks.append(asyncio.ensure_future(coro)))
    manager = survey_module.SurveyManager(ap)
    await manager.initialize()
    return manager


async def drain(manager):
    await asyncio.gather(*manager.ap.tasks)
    manager.ap.tasks.clear()


async def rows(engine):
    async with engine.connect() as conn:
        result = await conn.execute(
            sa.select(WorkspaceMetadata.workspace_uuid, WorkspaceMetadata.key, WorkspaceMetadata.value)
        )
        return {(workspace, key): value for workspace, key, value in result}


async def seed_instance_state(engine, *, count, events):
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(Metadata),
            [
                {'key': survey_module.BOT_RESPONSE_COUNT_KEY, 'value': str(count)},
                {'key': survey_module.SURVEY_TRIGGERED_KEY, 'value': json.dumps(events)},
            ],
        )


async def test_milestones_count_each_workspace_separately(engine, space):
    manager = await make_manager(engine)

    for _ in range(20):
        await manager.record_bot_response_success('ws-a')
    for _ in range(19):
        await manager.record_bot_response_success('ws-b')
    await drain(manager)

    assert space.events() == [('ws-a', 'bot_response_success_20')]
    assert await manager.get_pending_survey('ws-a') == SURVEY
    assert await manager.get_pending_survey('ws-b') is None

    await manager.record_bot_response_success('ws-b')
    await drain(manager)
    assert space.events()[-1] == ('ws-b', 'bot_response_success_20')
    assert await manager.get_pending_survey('ws-b') == SURVEY


async def test_event_fires_once_per_workspace(engine, space):
    manager = await make_manager(engine)

    for workspace in ('ws-a', 'ws-a', 'ws-b'):
        await manager.trigger_event(workspace, FIRST)
    await drain(manager)

    assert space.events() == [('ws-a', FIRST), ('ws-b', FIRST)]


async def test_concurrent_responses_are_all_counted(engine, space):
    manager = await make_manager(engine)

    await asyncio.gather(*(manager.record_bot_response_success('ws-a') for _ in range(20)))
    await drain(manager)

    assert (await rows(engine))[('ws-a', survey_module.BOT_RESPONSE_COUNT_KEY)] == '20'
    assert space.events() == [('ws-a', 'bot_response_success_20')]


async def test_counting_stops_after_last_milestone(engine, space):
    manager = await make_manager(engine)
    for _ in range(105):
        await manager.record_bot_response_success('ws-a')
    await drain(manager)

    assert space.events() == [('ws-a', 'bot_response_success_20'), ('ws-a', 'bot_response_success_100')]
    assert (await rows(engine))[('ws-a', survey_module.BOT_RESPONSE_COUNT_KEY)] == '100'


async def test_state_and_pending_survey_survive_restart(engine, space):
    manager = await make_manager(engine)
    await manager.trigger_event('ws-a', FIRST)
    await manager.record_bot_response_success('ws-a')
    await drain(manager)

    restarted = await make_manager(engine)
    assert await restarted.get_pending_survey('ws-a') == SURVEY
    await restarted.trigger_event('ws-a', FIRST)
    await restarted.record_bot_response_success('ws-a')
    assert restarted.ap.tasks == []
    assert (await rows(engine))[('ws-a', survey_module.BOT_RESPONSE_COUNT_KEY)] == '2'


async def test_self_hosted_keeps_state_recorded_per_instance(engine, space):
    await seed_instance_state(engine, count=19, events=[FIRST])
    manager = await make_manager(engine, mode=PersistenceMode.OSS_COMPAT)

    await manager.record_bot_response_success('ws-a')
    # The count row exists now, the triggered row was written with it.
    restarted = await make_manager(engine, mode=PersistenceMode.OSS_COMPAT)
    await restarted.trigger_event('ws-a', FIRST)
    await drain(manager)
    await drain(restarted)

    assert space.events() == [('ws-a', 'bot_response_success_20')]


async def test_self_hosted_keeps_instance_events_after_only_the_count_moved(engine, space):
    await seed_instance_state(engine, count=3, events=[FIRST])
    manager = await make_manager(engine, mode=PersistenceMode.OSS_COMPAT)
    await manager.record_bot_response_success('ws-a')

    restarted = await make_manager(engine, mode=PersistenceMode.OSS_COMPAT)
    await restarted.trigger_event('ws-a', FIRST)
    assert restarted.ap.tasks == []


async def test_cloud_ignores_state_mixed_across_tenants(engine, space):
    await seed_instance_state(engine, count=100, events=[FIRST, 'bot_response_success_100'])
    manager = await make_manager(engine)

    await manager.trigger_event('ws-a', FIRST)
    await manager.record_bot_response_success('ws-a')
    await drain(manager)

    assert space.events() == [('ws-a', FIRST)]
    assert (await rows(engine))[('ws-a', survey_module.BOT_RESPONSE_COUNT_KEY)] == '1'


async def test_load_failure_does_not_reset_stored_state(engine, space, monkeypatch):
    manager = await make_manager(engine)
    await manager.record_bot_response_success('ws-a')

    restarted = await make_manager(engine)
    with monkeypatch.context() as patch:
        patch.setattr(survey_module, 'get_workspace_metadata_map', AsyncMock(side_effect=RuntimeError('db down')))
        assert await restarted.get_pending_survey('ws-a') is None
        with pytest.raises(RuntimeError, match='db down'):
            await restarted.record_bot_response_success('ws-a')

    await restarted.record_bot_response_success('ws-a')
    assert (await rows(engine))[('ws-a', survey_module.BOT_RESPONSE_COUNT_KEY)] == '2'


@pytest.mark.parametrize('operation', ['respond', 'dismiss'])
@pytest.mark.parametrize('status', [200, 404, 503])
async def test_answering_clears_only_that_workspace(engine, space, operation, status):
    manager = await make_manager(engine)
    for workspace in ('ws-a', 'ws-b'):
        await manager.trigger_event(workspace, FIRST)
    await drain(manager)
    space.requests.clear()
    space.status = status

    body = {
        'survey_id': 'survey-123',
        'instance_id': survey_module.constants.instance_id,
        'workspace_id': 'ws-a',
    }
    if operation == 'respond':
        result = await manager.submit_response(
            'ws-a', 'survey-123', {'q': 'a'}, completed=False, user_email='user@example.com'
        )
        body |= {
            'answers': {'q': 'a'},
            'completed': False,
            'metadata': {
                'version': survey_module.constants.semantic_version,
                'instance_id': survey_module.constants.instance_id,
                'login_account': 'user@example.com',
                'account_type': 'space',
                'space_account_uuid': 'space-acc-1',
            },
        }
    else:
        result = await manager.dismiss_survey('ws-a', 'survey-123')

    assert result is (status == 200)
    assert space.requests == [(f'https://space.example/api/v1/survey/{operation}', body)]
    # A survey closed on Space (404 on respond) must stop showing as well.
    cleared = status == 200 or (status == 404 and operation == 'respond')
    for current in (manager, await make_manager(engine)):
        assert await current.get_pending_survey('ws-a') == (None if cleared else SURVEY)
        assert await current.get_pending_survey('ws-b') == SURVEY


async def test_answering_an_older_survey_keeps_the_pending_one(engine, space):
    manager = await make_manager(engine)
    await manager.trigger_event('ws-a', FIRST)
    await drain(manager)

    assert await manager.submit_response('ws-a', 'older-survey', {})
    assert await manager.get_pending_survey('ws-a') == SURVEY


async def test_no_survey_for_event_leaves_nothing_pending(engine, space):
    space.survey = None
    manager = await make_manager(engine)
    await manager.trigger_event('ws-a', FIRST)
    await drain(manager)
    assert await manager.get_pending_survey('ws-a') is None


@pytest.mark.parametrize('space_config', [{}, {'url': 'https://space.example', 'disable_telemetry': True}])
async def test_disabled_space_records_and_sends_nothing(engine, space, space_config):
    manager = await make_manager(engine, space_config=space_config)

    await manager.trigger_event('ws-a', FIRST)
    await manager.record_bot_response_success('ws-a')

    assert await manager.get_pending_survey('ws-a') is None
    assert await manager.submit_response('ws-a', 'survey-123', {}) is False
    assert await manager.dismiss_survey('ws-a', 'survey-123') is False
    assert await manager.submit_feedback('ws-a', 'A report', []) is False
    assert manager.ap.tasks == [] and space.requests == [] and await rows(engine) == {}


async def test_feedback_carries_workspace_and_reports_failures(engine, space):
    manager = await make_manager(engine)

    assert await manager.submit_feedback('ws-a', 'A report', [{'name': 'log.txt'}], user_email='user@example.com')
    url, body = space.requests[0]
    assert url == 'https://space.example/api/v1/survey/feedback'
    assert body['workspace_id'] == 'ws-a'
    assert body['content'] == 'A report'
    assert body['attachments'] == [{'name': 'log.txt'}]
    assert body['metadata']['login_account'] == 'user@example.com'

    space.status = 503
    assert await manager.submit_feedback('ws-a', 'A report', []) is False
    manager.ap.logger.warning.assert_called_once()
