from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.persistence.tenant_uow import CrossScopeTransactionError
from langbot.pkg.survey import manager as survey_module


def make_app(*, configured=True):
    return SimpleNamespace(
        logger=Mock(),
        instance_config=SimpleNamespace(data={'space': {'url': 'https://space.example'}} if configured else {}),
        persistence_mgr=SimpleNamespace(),
        workspace_service=SimpleNamespace(instance_uuid='instance-1'),
        user_service=SimpleNamespace(
            get_user_by_email=AsyncMock(
                return_value=SimpleNamespace(account_type='cloud', space_account_uuid='account-1')
            )
        ),
    )


class FakeUnitOfWork:
    def __init__(self):
        self.entered = False
        self.exited = False

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, *_args):
        self.exited = True


@pytest.mark.asyncio
async def test_instance_transaction_uses_cloud_uow_after_inherited_scope_error():
    app = make_app()
    uow = FakeUnitOfWork()
    app.persistence_mgr.current_session = Mock(side_effect=CrossScopeTransactionError('inherited'))
    app.persistence_mgr.mode = SimpleNamespace(value='cloud_runtime')
    app.persistence_mgr.instance_discovery_uow = Mock(return_value=uow)
    manager = survey_module.SurveyManager(app)

    async with manager._instance_transaction():
        assert uow.entered is True

    assert uow.exited is True
    app.persistence_mgr.instance_discovery_uow.assert_called_once_with('instance-1')


@pytest.mark.asyncio
async def test_instance_transaction_reuses_active_session_without_opening_cloud_uow():
    app = make_app()
    app.persistence_mgr.current_session = Mock(return_value=object())
    app.persistence_mgr.mode = SimpleNamespace(value='cloud_runtime')
    app.persistence_mgr.instance_discovery_uow = Mock(side_effect=AssertionError('unexpected UoW'))
    manager = survey_module.SurveyManager(app)

    async with manager._instance_transaction():
        pass

    app.persistence_mgr.instance_discovery_uow.assert_not_called()


@pytest.mark.asyncio
async def test_instance_transaction_requires_cloud_uow_when_scope_is_missing():
    app = make_app()
    app.persistence_mgr.current_session = Mock(return_value=None)
    app.persistence_mgr.mode = SimpleNamespace(value='cloud_runtime')
    manager = survey_module.SurveyManager(app)

    with pytest.raises(RuntimeError, match='explicit instance UoW'):
        async with manager._instance_transaction():
            pass


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.request = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def post(self, url, json):
        self.request = (url, json)
        return self.response


@pytest.mark.asyncio
async def test_submit_feedback_sends_metadata_and_accepts_success(monkeypatch):
    app = make_app()
    manager = survey_module.SurveyManager(app)
    manager._space_url = 'https://space.example'
    response = SimpleNamespace(status_code=200)
    client = FakeClient(response)
    monkeypatch.setattr(survey_module.httpx, 'AsyncClient', lambda **_kwargs: client)

    result = await manager.submit_feedback('A report', [{'name': 'log.txt'}], user_email='user@example.com')

    assert result is True
    assert client.request == (
        'https://space.example/api/v1/survey/feedback',
        {
            'instance_id': survey_module.constants.instance_id,
            'content': 'A report',
            'attachments': [{'name': 'log.txt'}],
            'metadata': {
                'version': survey_module.constants.semantic_version,
                'instance_id': survey_module.constants.instance_id,
                'login_account': 'user@example.com',
                'account_type': 'cloud',
                'space_account_uuid': 'account-1',
            },
        },
    )


@pytest.mark.asyncio
async def test_submit_feedback_fails_closed_for_unconfigured_and_failed_transport(monkeypatch):
    app = make_app(configured=False)
    manager = survey_module.SurveyManager(app)
    assert await manager.submit_feedback('A report', []) is False

    app = make_app()
    manager = survey_module.SurveyManager(app)
    manager._space_url = 'https://space.example'
    response = SimpleNamespace(status_code=503)
    client = FakeClient(response)
    monkeypatch.setattr(survey_module.httpx, 'AsyncClient', lambda **_kwargs: client)
    monkeypatch.setattr(survey_module.httpclient, 'response_text', AsyncMock(return_value='busy'))

    assert await manager.submit_feedback('A report', []) is False
    app.logger.warning.assert_called_once()

    monkeypatch.setattr(survey_module.httpx, 'AsyncClient', Mock(side_effect=RuntimeError('offline')))
    assert await manager.submit_feedback('A report', []) is False
    assert app.logger.warning.call_count == 2
