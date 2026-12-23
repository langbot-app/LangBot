"""Exercise workspace disclosure and approval against real workspace and pipeline tables."""

import dataclasses
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.api.authz import Permission
from langbot.pkg.api.context import PrincipalContext, PrincipalType
from langbot.pkg.api.http.service.assistant import AssistantService
from langbot.pkg.api.http.service.assistant_disclosure import is_write
from langbot.pkg.api.http.service.assistant_tools import execute_tool
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from tests.integration.api.test_application_foundation import context, foundation  # noqa: F401
from tests.integration.api.test_application_resources import resources  # noqa: F401

pytestmark = pytest.mark.e2e


def member(permissions):
    return dataclasses.replace(
        context(permissions=permissions),
        auth_type='user-token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='test-member'),
    )


async def test_workspace_disclosure_and_approved_pipeline_lifecycle(resources):  # noqa: F811
    api, ap, engine = resources
    ap.application_api = api
    service = AssistantService(ap)
    manager = member({Permission.RESOURCE_VIEW, Permission.RESOURCE_MANAGE, Permission.RUNTIME_OPERATE})
    reader = member({Permission.RESOURCE_VIEW})
    model = SimpleNamespace(
        model_entity=SimpleNamespace(name='scripted', abilities=['func_call'], extra_args={}),
        provider=SimpleNamespace(invoke_llm=AsyncMock()),
    )
    ap.model_mgr.get_model_by_uuid = AsyncMock(return_value=model)

    found = await execute_tool(ap, reader, 'workspace_search', {'query': 'pipeline.list', 'domain': 'pipeline'})
    assert 'pipeline.list' in {op['id'] for op in found}
    desc = await execute_tool(ap, reader, 'workspace_describe', {'operation_id': 'pipeline.get'})
    assert desc['risk'] == 'read'
    assert desc['input_schema']['required'] == ['pipeline_uuid']
    assert set(desc['input_schema']['properties']) == {'pipeline_uuid'}
    assert not is_write('workspace_call', {'operation_id': 'pipeline.list'})

    async def stored():
        async with engine.connect() as connection:
            return (await connection.execute(sa.select(LegacyPipeline.uuid, LegacyPipeline.workspace_uuid))).all()

    async def approve(operation, arguments, before, *, dangerous=False):
        call = {'operation_id': operation, 'arguments': arguments}
        assert is_write('workspace_call', call)
        model.provider.invoke_llm.side_effect = [
            Message(
                role='assistant',
                tool_calls=[
                    {
                        'id': 'change',
                        'type': 'function',
                        'function': {'name': 'workspace_call', 'arguments': json.dumps(call)},
                    }
                ],
            ),
            Message(role='assistant', content='Completed'),
        ]
        cid = (await service.create(manager))['uuid']
        pending = await service.turn(manager, cid, 0, text='Apply change', model_uuid='scripted')
        assert pending['status'] == 'approval'
        assert service.public_view(pending)['pending'][0]['arguments'] == call
        assert await stored() == before
        if dangerous:
            from langbot.pkg.api.http.service.assistant import AssistantError

            with pytest.raises(AssistantError, match='dangerous_confirmation_required'):
                await service.turn(manager, cid, 1, approved=True)
        result = await service.turn(manager, cid, 1, approved=True, confirm_dangerous=dangerous)
        assert result['status'] == 'ready'
        tool = next(msg for msg in result['messages'] if msg['role'] == 'tool')
        payload = json.loads(tool['content'])
        assert payload['ok'] is True
        return payload['result']

    args = {'pipeline_data': {'name': 'approval-e2e', 'config': {'ai': {}}}}
    denied = await execute_tool(ap, reader, 'workspace_call', {'operation_id': 'pipeline.create', 'arguments': args})
    assert denied['ok'] is False and denied['error']['code'] == 'not_found'
    assert await stored() == []
    uuid = await approve('pipeline.create', args, [])
    assert await stored() == [(uuid, manager.workspace_uuid)]
    listed = await execute_tool(ap, reader, 'workspace_call', {'operation_id': 'pipeline.list'})
    assert listed['ok'] is True
    assert [(row['uuid'], row['name']) for row in listed['result']] == [(uuid, 'approval-e2e')]
    await approve('pipeline.delete', {'pipeline_uuid': uuid}, [(uuid, manager.workspace_uuid)], dangerous=True)
    assert await stored() == []
