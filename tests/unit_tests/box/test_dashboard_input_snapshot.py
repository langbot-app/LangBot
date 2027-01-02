"""Bridge a dashboard upload into the existing network Host Box fixture."""

import base64
import json
from dataclasses import replace
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.runner.input import AgentInput
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

from langbot.pkg.agent.runner import input_spool
from langbot.pkg.agent.runner.session_registry import AgentRunSessionRegistry
from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.agent.runner.output_files import run_artifact_context
from langbot.pkg.plugin import agent_run_support, input_attachment_actions
from tests.integration.storage.test_dashboard_artifact_inputs import _admit, _part, _socket
from tests.unit_tests.agent.test_input_spool import _Handler
from tests.unit_tests.box import test_network_file_transfer as transfers
from tests.unit_tests.plugin.test_connector_event_inline_media import _event, _file_query
from tests.unit_tests.plugin.test_connector_methods import configure_handler, create_mock_connector
from tests.utils import box as fixture_box
from tests.unit_tests.box.test_network_file_transfer import network_files  # noqa: F401
from tests.utils.artifact_store import _artifact_store, named_key_context  # noqa: F401


@pytest.fixture(autouse=True)
def scoped_workspace(monkeypatch):
    # The network-only fixture normally uses a short label. Scoped upload keys require a UUID.
    workspace = str(uuid.uuid4())
    context = replace(transfers._CONTEXT, workspace_uuid=workspace)
    monkeypatch.setattr(fixture_box, 'BOX_CONTEXT', context)
    monkeypatch.setattr(transfers, '_CONTEXT', context)
    monkeypatch.setattr(
        transfers, '_ACTION_CONTEXT', transfers._ACTION_CONTEXT.model_copy(update={'workspace_uuid': workspace})
    )


async def _plugin_events(query, box, body, asset):
    connector = create_mock_connector()
    connector.ap.artifact_service = box.service.ap.artifact_service
    connector._prepare_workspace_context.return_value = box.context, []
    plugin_query = _file_query(0)
    object.__setattr__(plugin_query, '_execution_context', box.context)

    async def echo(payload, **kwargs):
        encoded = json.dumps(payload)
        assert asset not in encoded
        for view in (payload['event'], payload['event']['message_event']):
            for item in view['message_chain'][1:]:
                assert base64.b64decode(item['base64'].split(',', 1)[1]) == body
        return {'event_context': json.loads(encoded)}

    handler = configure_handler(connector, Mock())
    handler.emit_event = AsyncMock(side_effect=echo)
    for _ in range(2):
        plugin_query.message_event.message_chain = plugin_query.message_chain = query.message_chain
        response = await connector.emit_event(_event(plugin_query))
        query.message_chain = response.event.message_chain
        assert query.message_chain[1]._dashboard_upload.artifact_id == asset
        assert not query.message_chain[1].base64
    assert handler.emit_event.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('box_first', [False, True])
@pytest.mark.parametrize('plugins', [False, True])
async def test_dashboard_runner_and_box_share_bytes_but_recheck_grant(
    network_files,  # noqa: F811
    monkeypatch,
    box_first,
    plugins,
):
    box = network_files
    query = box.query
    app = box.service.ap
    service = app.artifact_service
    owner = await named_key_context(app, box.context)
    case = SimpleNamespace(a=SimpleNamespace(app=app), context=owner)
    body = bytes(range(256)) * 8192
    upload = await service.create_legacy_upload(
        owner,
        owner_type='upload_document',
        owner='api-key:' + owner.principal.api_key_uuid,
        key='dashboard.bin',
        filename='original.bin',
        value=body,
    )
    query.message_chain = await _admit(case, _socket(case), [_part(upload), _part(upload)])
    baseline = input_spool._memory_bytes
    blob_reads = []

    def record(_conn, _cursor, sql, *_args):
        if 'content_objects.value' in sql.lower():
            blob_reads.append(sql)

    engine = app.persistence_mgr.get_db_engine().sync_engine
    sa.event.listen(engine, 'before_cursor_execute', record)
    if plugins:
        await _plugin_events(query, box, body, upload['artifact']['id'])
        assert input_spool._memory_bytes == baseline + len(body)
        assert len(blob_reads) == 1
    state = run_context(query)
    run_context(query).inputs.prepare(query, AgentInput())
    context = run_artifact_context(query)
    assert await run_context(query).inputs.bind(app, query, context)
    registry = AgentRunSessionRegistry()
    monkeypatch.setattr(agent_run_support, 'get_session_registry', lambda: registry)
    run_id = state.box.binding.run_id
    await registry.register(
        run_id=run_id,
        runner_id='plugin:test/runner/default',
        query_id=query.query_id,
        plugin_identity='test/runner',
        resources=AgentResources().model_dump(mode='json'),
        available_apis={'input_attachments': True, 'box': True},
        execution_query=query,
        workspace_id=box.context.workspace_uuid,
    )
    handler = _Handler()
    handler.ap = app
    handler._require_plugin_action_context = AsyncMock(return_value=(box.action_context, None))
    input_attachment_actions.register(handler)
    raw = handler.actions[PluginToRuntimeAction.READ_INPUT_ATTACHMENT]
    args = {'run_id': run_id, 'ref': 'att-1', 'caller_plugin_identity': 'test/runner', 'offset': 255, 'length': 3}
    reads = AsyncMock(wraps=service.read_bound_run_inputs)
    monkeypatch.setattr(service, 'read_bound_run_inputs', reads)

    async def runner_read():
        response = await raw(args)
        assert response.code == 0 and base64.b64decode(response.data['content']) == body[255:258]

    async def box_read():
        result = await box.runner.import_attachments(query, ['att-1'])
        item = result['items'][0]
        assert item['name'] == 'original.bin'
        assert await box.client.download_file(state.box.binding.session_id, item['path'], box.action_context) == body

    try:
        first, second = (box_read, runner_read) if box_first else (runner_read, box_read)
        await first()
        await second()
        assert reads.await_count == 2
        assert len(blob_reads) == 1
        assert reads.await_args_list[0].kwargs['cached'].get(upload['artifact']['id']) == (body if plugins else None)
        assert reads.await_args_list[1].kwargs['cached'].get(upload['artifact']['id']) == body
        assert state.inputs.read_bytes == 0 and state.inputs.spool._returned == 3
        assert input_spool._memory_bytes == baseline + len(body)
        await service.release_run_inputs(context)
        with pytest.raises(FileNotFoundError):
            await raw(args)
        with pytest.raises(FileNotFoundError):
            await box.runner.import_attachments(query, ['att-2'])
        assert set(state.box.binding.imported) == {'att-1'}
    finally:
        sa.event.remove(engine, 'before_cursor_execute', record)
        await box.service.cleanup_run_files(query)
        await service.release_run_inputs(context)
        state.release()
        assert state.inputs.drained.is_set()
        with pytest.raises(input_spool.SpoolError):
            run_context(query).inputs.get_spool()
        await registry.unregister(run_id)
    assert input_spool._memory_bytes == baseline
