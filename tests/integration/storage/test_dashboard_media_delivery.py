"""Plugin round-trip of a real dashboard upload after the temporary alias is consumed."""

import asyncio
import base64
import json
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.http.controller.groups.files import dashboard_document_uploads
from langbot.pkg.platform.adapters.websocket.adapter import WebSocketAdapter
from langbot.pkg.platform.sources.websocket_adapter import (
    WebSocketConnection,
    WebSocketSession,
    platform_events,
)
from tests.integration.storage.artifact_helpers import (
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.unit_tests.plugin.test_connector_event_inline_media import _event, _file_query
from tests.unit_tests.plugin.test_connector_methods import configure_handler, create_mock_connector


@pytest.mark.integration
@pytest.mark.asyncio
async def test_accepted_dashboard_document_survives_plugin_echo(artifact_replicas):  # noqa: F811
    case = artifact_replicas
    app = case.a.app
    content = b'first upload'
    upload = await app.artifact_service.create_legacy_upload(
        case.context,
        owner_type='upload_document',
        owner='account:' + case.context.account_uuid,
        key='document.pdf',
        filename='document.pdf',
        value=content,
        mime_type='application/pdf',
    )
    chain = [{'type': 'File', 'path': upload['file_key']}]
    adapter = WebSocketAdapter.model_construct(ap=app, logger=app.logger)
    adapter.websocket_person_session = WebSocketSession(id='person')
    connection = WebSocketConnection(
        instance_uuid=case.context.instance_uuid,
        workspace_uuid=case.context.workspace_uuid,
        placement_generation=case.context.placement_generation,
        pipeline_uuid='test',
        websocket=None,
        session_type='person',
    )
    received = asyncio.get_running_loop().create_future()

    async def listener(event, adapter):
        received.set_result(event)

    adapter.listeners = {platform_events.FriendMessage: listener}
    async with dashboard_document_uploads(app, case.context, chain) as docs:
        await adapter.handle_websocket_message(connection, {'message': chain}, document_uploads=docs)
    event = await asyncio.wait_for(received, 3)
    assert await app.storage_mgr.content_store.alias_ref(case.context, upload['file_key']) is None

    query = _file_query(0)
    query.message_chain = event.message_chain
    query.message_event = event
    object.__setattr__(query, '_execution_context', case.a.context)
    connector = create_mock_connector()
    connector.ap.artifact_service = app.artifact_service
    connector._prepare_workspace_context.return_value = case.a.context, []

    async def echo(payload, **kwargs):
        serialized = json.dumps(payload)
        assert upload['artifact']['id'] not in serialized
        assert (
            payload['event']['message_chain'][-1]['base64']
            == 'data:application/pdf;base64,' + base64.b64encode(content).decode()
        )
        return {'event_context': json.loads(serialized)}

    handler = configure_handler(connector, Mock())
    handler.emit_event = AsyncMock(side_effect=echo)
    result = await connector.emit_event(_event(query))
    restored = result.event.message_chain[-1]
    assert not restored.base64 and restored._dashboard_upload.artifact_id == upload['artifact']['id']
    history = json.dumps(adapter.get_websocket_messages('test', 'person'))
    assert upload['artifact']['id'] not in history and base64.b64encode(content).decode() not in history
