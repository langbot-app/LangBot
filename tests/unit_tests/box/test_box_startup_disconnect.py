"""Connection loss can arrive after the handshake, before startup publishes readiness."""

import asyncio
import logging
from types import SimpleNamespace

import pytest
from langbot_plugin.box.errors import BoxRuntimeUnavailableError
from langbot_plugin.box.models import SandboxAdmissionPolicy

from langbot.pkg.box.connector import BoxRuntimeConnector
from langbot.pkg.box.service import BoxService
from tests.utils.box import BOX_CONTEXT, make_app


@pytest.mark.parametrize('cloud', [False, True], ids=['standalone', 'cloud'])
async def test_disconnect_during_startup_cannot_publish_a_stale_connection(monkeypatch, cloud):
    async def connect(connector):
        if not cloud:
            await connector.runtime_disconnect_callback(connector)
            return

        async def readiness():
            # The last readiness response and EOF may arrive together.
            await connector.runtime_disconnect_callback(connector)
            return {'name': 'nsjail', 'available': True, 'readiness': {'mode': 'grant_enforced'}}

        connector.client.get_backend_info = readiness

    monkeypatch.setattr(BoxRuntimeConnector, 'initialize', connect)
    app = make_app(logging.getLogger(__name__))
    if cloud:
        app.deployment = SimpleNamespace(multi_workspace_enabled=True)
        app.instance_config.data['box'].update(
            backend='nsjail',
            runtime={'endpoint': 'ws://box:5410'},
            admission=SandboxAdmissionPolicy(required=True, workspace_quota_mb=32).model_dump(),
        )
    service = BoxService(app)
    try:
        if cloud:
            with pytest.raises(BoxRuntimeUnavailableError):
                await service.initialize()
        else:
            await service.initialize()
            with pytest.raises(BoxRuntimeUnavailableError):
                await service.get_sessions(BOX_CONTEXT)
        assert not service.available
        status = await service.get_status(BOX_CONTEXT)
        assert not status['available'] and 'disconnect' in status['connector_error'].lower()
    finally:
        await service.shutdown()


async def test_shutdown_while_connecting_wins_over_late_startup(monkeypatch):
    connecting, finish = asyncio.Event(), asyncio.Event()

    async def connect(connector):
        connecting.set()
        await finish.wait()

    monkeypatch.setattr(BoxRuntimeConnector, 'initialize', connect)
    service = BoxService(make_app(logging.getLogger(__name__)))
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(service.initialize())
        await connecting.wait()
        await service.shutdown()
        finish.set()

    assert not service.available
    assert not (await service.get_status(BOX_CONTEXT))['available']
