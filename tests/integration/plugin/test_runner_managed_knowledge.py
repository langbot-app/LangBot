"""Host KB selection through the real LocalAgent retrieval boundary, without a model."""

import asyncio
import importlib
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as Box
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.agent.runner import context_extensions
from langbot.pkg.agent.runner.host_models import AgentBinding, AgentEventEnvelope, BindingScope
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.plugin.connector import PluginRuntimeConnector
from tests.unit_tests.agent import test_debug_prompt as probe

harness = probe.harness

pytestmark = [pytest.mark.integration, pytest.mark.sdk_core, pytest.mark.contract('execution_routing')]


@pytest.fixture
def assembler(monkeypatch):
    plugin = Path(__file__).resolve().parents[3] / 'plugins/Runner/LocalAgent'
    monkeypatch.syspath_prepend(str(plugin))
    for name in list(sys.modules):
        if name == 'pkg' or name.startswith('pkg.'):
            monkeypatch.delitem(sys.modules, name)
    try:
        yield importlib.import_module('pkg.context_pipeline').ContextAssembler
    finally:
        for name in list(sys.modules):
            if name == 'pkg' or name.startswith('pkg.'):
                sys.modules.pop(name)


@pytest.mark.parametrize(
    'case',
    [
        'disabled',
        'revoked',
        'timeout',
        'offline',
        'workflow',
        'recovery',
        'pipeline',
        'pipeline-empty',
    ],
)
async def test_managed_engine_never_falls_back_to_document_search(harness, assembler, case, monkeypatch):
    ap = harness
    descriptor = probe.install_descriptor(ap)
    descriptor.config_schema.append({'name': 'knowledge-bases', 'type': 'knowledge-base-multi-selector'})
    descriptor.capabilities.knowledge_retrieval = True
    descriptor.permissions.knowledge_bases = ['retrieve']
    execution = ExecutionContext.from_request(probe.request_context(), bot_uuid='bot')
    engine = Box(
        workspace_uuid='workspace-a',
        plugin_author='third',
        plugin_name='Journal',
        enabled=case != 'disabled',
        tombstoned_at=None,
        permission_declaration={
            'capabilities': ['agent.context'],
            'agent_context': {'required_tool': 'search_entry', 'managed_knowledge': True},
        },
        permission_grants={'capabilities': [] if case == 'revoked' else ['agent.context']},
    )
    installation = Box(
        workspace_uuid='workspace-a',
        plugin_author=descriptor.plugin_author,
        plugin_name=descriptor.plugin_name,
        enabled=True,
        permission_declaration=None,
        permission_grants=None,
    )
    ap.application_api = Box(_operations={})
    conn = ap.plugin_connector
    conn.require_workspace_context = AsyncMock(return_value=execution)
    conn._load_workspace_settings = AsyncMock(return_value=[installation, engine])
    conn._select_setting = PluginRuntimeConnector._select_setting
    conn.runner_installations = PluginRuntimeConnector.runner_installations.__get__(conn)
    conn._runtime_available = lambda: case != 'offline'
    conn._binding_from_setting = lambda ctx, row: row

    async def stall(*args, **kwargs):
        await asyncio.sleep(10)

    emit = AsyncMock(side_effect=stall)
    conn._runtime_handler = lambda: Box(installation_scope=lambda _: nullcontext(), emit_event=emit)
    monkeypatch.setattr(context_extensions, 'TIME_BUDGET', 0.02)

    async def get_kb(ctx, key):
        return Box(
            get_name=lambda: key,
            knowledge_base_entity=Box(
                knowledge_engine_plugin_id='third/Journal' if key == 'memory' else 'example/Documents'
            ),
        )

    ap.rag_mgr = Box(get_knowledge_base_by_uuid=get_kb)
    event = AgentEventEnvelope(
        event_id='evt',
        event_type='message.received',
        source='webui',
        workspace_id='workspace-a',
        conversation_id='chat',
        input={'text': 'find the manual'},
        delivery={'surface': 'test'},
    )
    pipeline = case.startswith('pipeline')
    binding = AgentBinding(
        binding_id='workflow:step' if case == 'workflow' else 'direct',
        scope=BindingScope(scope_type='agent', scope_id='agent'),
        runner_id=probe.RUNNER_ID,
        runner_config={'knowledge-bases': ['docs', 'memory']},
        agent_id='agent',
        processor_type='pipeline' if pipeline else 'agent',
        processor_id='agent',
    )
    adapter = {'_execution_context': execution}
    if case == 'recovery':
        adapter['_recovery'] = {'run_id': 'recovery', 'request': {'mode': 'resume', 'events': []}}
    if pipeline:
        from langbot.pkg.agent.runner.execution_context import build_execution_query

        adapter['_query'] = build_execution_query(event, [], execution)
        adapter['_query'].variables['_knowledge_base_uuids'] = [] if case == 'pipeline-empty' else ['memory', 'docs']
    async for _ in ap.agent_run_orchestrator.run(event, binding, adapter_context=adapter):
        pass
    conn._load_workspace_settings.assert_awaited_once_with(execution)
    assert emit.await_count == (case == 'timeout')
    ctx, _, prompt = conn.observations[0]
    assert [kb.kb_id for kb in ctx.resources.knowledge_bases] == ['docs', 'memory']
    assert ctx.context.selected_knowledge_base_ids == ['docs', 'memory']
    assert binding.runner_config['knowledge-bases'] == ['docs', 'memory']
    api = Box(
        get_allowed_knowledge_bases=lambda: ctx.resources.knowledge_bases,
        get_prompt=AsyncMock(return_value=prompt),
        retrieve_knowledge=AsyncMock(return_value=[{'content': 'manual excerpt'}]),
    )
    frame = await assembler(api, ctx).load_frame()
    expected = [] if case == 'pipeline-empty' else ['docs']
    assert [call.kwargs['kb_id'] for call in api.retrieve_knowledge.await_args_list] == expected
    assert [chunk.kb_id for chunk in frame.rag_chunks] == expected
    assert ('manual excerpt' in str(frame.rag)) == bool(expected)
