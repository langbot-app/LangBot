from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import quart
import sqlalchemy as sa

from langbot.pkg.api.http.controller.groups.onboarding import OnboardingRouterGroup
from langbot.pkg.api.http.service.onboarding import OnboardingService, RUNNER
from langbot.pkg.entity.persistence.bot import Bot, BotAdmin
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from tests.integration.api.test_application_foundation import context
from tests.integration.api.test_pipeline_bot_write_validation import write_foundation, writes  # noqa: F401


@pytest.mark.onboarding
@pytest.mark.contract('onboarding_journey')
@pytest.mark.contract('onboarding_new_preset')
@pytest.mark.asyncio
@pytest.mark.parametrize(
    'write_foundation', ['sqlite', pytest.param('postgres', marks=pytest.mark.postgres)], indirect=True
)
async def test_scenario_http_journey(writes, monkeypatch):  # noqa: F811
    api, ap, engine, _, config = writes
    ap.application_api = api
    ap.onboarding_service = OnboardingService(ap)
    ap.box_service = None
    ap.provider_service = SimpleNamespace(get_providers=AsyncMock(return_value=[]))
    ap.ver_mgr = SimpleNamespace(get_current_version=lambda: 'test')
    ap.platform_mgr = SimpleNamespace(remove_bot=AsyncMock(), adapter_dict={})
    ap.pipeline_mgr.load_pipeline = AsyncMock()
    monkeypatch.setattr(
        'langbot.pkg.api.http.service.onboarding.workspace_operation_grants',
        AsyncMock(return_value={'langbot-team/LocalAgent': ['bot.delete']}),
    )
    config['ai']['runner_config'][RUNNER] = {'model': {'primary': 'original-model'}}
    async with engine.begin() as connection:
        await connection.run_sync(BotAdmin.__table__.create)
        await connection.execute(sa.update(LegacyPipeline).values(config=config))
        for bot_uuid in ['bot-a', 'bot-b']:
            await connection.execute(
                sa.insert(Bot).values(
                    uuid=bot_uuid,
                    workspace_uuid='workspace-a',
                    name=bot_uuid,
                    description='',
                    adapter='onebot-v11',
                    adapter_config={},
                    event_bindings=[{'id': 'r', 'target_type': 'pipeline', 'target_uuid': 'pipeline-a'}],
                )
            )
    app = quart.Quart(__name__)
    await OnboardingRouterGroup(ap, app).initialize()
    client = app.test_client()
    headers = {'Authorization': 'Bearer test-token'}
    base = '/api/v1/onboarding/scenarios'
    listing = await client.get(base, headers=headers)
    assert listing.status_code == 200, await listing.get_json()
    assert len((await listing.get_json())['data']['scenarios']) == 4
    body = {'bot_uuid': 'bot-a', 'pipeline_uuid': 'pipeline-a', 'answers': {}}

    async def post(scenario, action, status=200):
        response = await client.post(f'{base}/{scenario}/{action}', headers=headers, json=body)
        payload = await response.get_json()
        assert response.status_code == status, payload
        return payload.get('data')

    await post('personal-agent', 'apply', 400)
    body['owner_session_id'] = 'person_42'
    plan = await post('personal-agent', 'preview')
    assert plan['pipeline_will_be_created']
    assert plan['extensions_preferences']['workspace_operations'] == ['bot.delete']
    assert plan['message_policy']['trigger']['access-control']['whitelist'] == ['person_42']
    result = await post('personal-agent', 'apply')
    assert result['pipeline_created'] and result['pipeline_uuid'] != 'pipeline-a'
    body['pipeline_uuid'] = result['pipeline_uuid']
    assert not (await post('personal-agent', 'preview'))['pipeline_will_be_created']
    assert not (await post('personal-agent', 'apply'))['pipeline_created']
    async with ap.persistence_mgr.tenant_scope('workspace-a'):
        assert (await ap.pipeline_service.get_pipeline(context(), 'pipeline-a'))['config'] == config
        private = await ap.pipeline_service.get_pipeline(context(), body['pipeline_uuid'])
        assert private['config']['ai']['runner_config'][RUNNER]['model']['primary'] == 'original-model'
        assert private['extensions_preferences']['workspace_operations'] == ['bot.delete']
        admins = await ap.bot_service.get_bot_admins(context(), 'bot-a')
        assert [entry['launcher_id'] for entry in admins] == ['42']
        with pytest.raises(ValueError, match='personal_pipeline_cannot_be_default'):
            await ap.pipeline_service.update_pipeline(context(), body['pipeline_uuid'], {'is_default': True})
        assert all(
            route['target_uuid'] == 'pipeline-a'
            for route in await ap.bot_service._build_default_event_bindings(context())
        )
    for scenario, answers in [
        ('companion', {'persona': 'Cat'}),
        ('team-assistant', {'team_name': 'Ops', 'purpose': 'Runbooks'}),
        ('customer-service', {'business_name': 'Shop', 'scope': 'Orders', 'handoff_contact': 'Support'}),
    ]:
        body['answers'] = answers
        preview = await post(scenario, 'preview')
        assert not preview['pipeline_will_be_created'] and not preview['extensions_preferences']['workspace_operations']
        assert not (await post(scenario, 'apply'))['pipeline_created']
        async with ap.persistence_mgr.tenant_scope('workspace-a'):
            actual = await ap.pipeline_service.get_pipeline(context(), body['pipeline_uuid'])
            assert actual['extensions_preferences']['workspace_operations'] == []

    # A new scenario is only a YAML file: flags alone give it nickname triggers,
    # a group allowlist and knowledge-only tools, with no code naming it.
    from langbot.pkg.api.http.service import onboarding

    shipped = dict(onboarding.presets())
    extra = {
        **shipped['team-assistant'],
        'id': 'qa-new-scenario',
        'order': 99,
        'knowledge_only': True,
        'nickname_question': 'team_name',
        'workspace_operations': None,
    }
    monkeypatch.setattr(onboarding, 'presets', lambda: {**shipped, 'qa-new-scenario': extra})
    listing = await client.get(base, headers=headers)
    assert [item['id'] for item in (await listing.get_json())['data']['scenarios']][-1] == 'qa-new-scenario'
    body.update(answers={'team_name': 'Ops', 'purpose': 'Runbooks'}, group_session_ids=['group_7'])
    preview = await post('qa-new-scenario', 'preview')
    assert preview['message_policy']['trigger']['access-control']['whitelist'] == ['group_7']
    assert preview['message_policy']['trigger']['group-respond-rules']['prefix'] == ['Ops']
    assert preview['pipeline_config']['onboarding']['knowledge_only'] is True
    assert not (await post('qa-new-scenario', 'apply'))['pipeline_created']
    # Allowlisting groups stays limited to scenarios that declare it.
    await post('companion', 'preview', 400)
