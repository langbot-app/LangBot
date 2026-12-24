"""Cancellation across both RPC hops, including a later installation in a batch."""

import asyncio
from types import SimpleNamespace

import pytest

from langbot_plugin.api.definition.components.common.event_listener import EventListener
from langbot_plugin.api.definition.components.tool.tool import Tool
from langbot_plugin.entities.io.actions.enums import RuntimeToPluginAction
from langbot_plugin.runtime.plugin.container import RuntimeContainerStatus
from tests.integration.plugin.test_rag_file_transfer_protocol import BINDING, protocol_stack


@pytest.mark.asyncio
@pytest.mark.sdk_core
@pytest.mark.parametrize('operation', ['event', 'batch', 'tool'])
async def test_core_cancellation_reaches_active_plugin(tmp_path, monkeypatch, operation):
    async with protocol_stack(tmp_path, monkeypatch, 'shared', BINDING) as stack:
        bindings = [BINDING]
        if operation == 'batch':
            first = BINDING.model_copy(update={'installation_uuid': '00000000-0000-4000-8000-000000000002'})
            stack.runtime.activate_installation_binding(first)
            bindings.insert(0, first)
        component = SimpleNamespace(
            kind=Tool.__kind__ if operation == 'tool' else EventListener.__kind__, metadata=SimpleNamespace(name='slow')
        )
        plugin = SimpleNamespace(
            status=RuntimeContainerStatus.INITIALIZED,
            enabled=True,
            components=[SimpleNamespace(manifest=component)],
            _runtime_plugin_handler=stack.bridge,
        )
        monkeypatch.setattr(stack.runtime.plugin_mgr, 'plugins_for_binding', lambda b: [plugin] if b == BINDING else [])
        entered, cancelled = asyncio.Event(), asyncio.Event()

        @stack.plugin.action(RuntimeToPluginAction.EMIT_EVENT)
        @stack.plugin.action(RuntimeToPluginAction.CALL_TOOL)
        async def slow_action(data):
            assert stack.plugin.current_action_context == BINDING
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        event = {
            'query_id': 1,
            'event_name': 'PersonCommandSent',
            'event': {
                'event_name': 'PersonCommandSent',
                'launcher_type': 'person',
                'launcher_id': 'launcher',
                'sender_id': 'sender',
                'command': 'demo',
                'params': [],
                'text_message': '/demo',
                'is_admin': False,
            },
        }
        with stack.core.installation_scope(bindings[0]):
            if operation == 'tool':
                call = stack.core.call_tool('slow', {}, {}, 1)
            else:
                call = stack.core.emit_event(event, installation_bindings=bindings if operation == 'batch' else None)
            task = asyncio.create_task(call)

        try:
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(cancelled.wait(), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
