"""Reusable probes for the in-tree LocalAgent, real Core and standalone SDK Runtime."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
from dataclasses import dataclass
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Any

import pytest

from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories

LOCAL_RUNNER_ID = 'plugin:langbot-team/LocalAgent/default'
FAKE_PROVIDER_UUID = 'e2e-fake-provider'
FAKE_MODEL_UUID = 'e2e-fake-local-agent-model'
E2E_TOOL_NAME = 'e2e_lookup'
E2E_KB_UUID = 'e2e-kb-local-agent'


def _local_agent_repo() -> Path:
    """Use the same official source pin as the plugin identity contracts."""
    from tests.utils.legacy_plugin_contract import verified_plugin_root

    return verified_plugin_root(files_key='local_agent_files') / 'Runner' / 'LocalAgent'


def package_local_agent_plugin(tmpdir: Path) -> Path:
    """Package the verified official plugin for the real local-install flow."""
    local_agent_src = _local_agent_repo()
    if not (local_agent_src / 'manifest.yaml').exists():
        pytest.fail(f'LocalAgent manifest not found at {local_agent_src}', pytrace=False)

    package_source = tmpdir / 'local-agent-package'
    ignore = shutil.ignore_patterns(
        '.git',
        '.venv*',
        '__pycache__',
        '.pytest_cache',
        '.ruff_cache',
        'build',
        'dist',
    )
    shutil.copytree(local_agent_src, package_source, ignore=ignore)
    archive_path = Path(
        shutil.make_archive(
            str(tmpdir / 'langbot-local-agent'),
            'zip',
            root_dir=package_source,
        )
    )
    shutil.rmtree(package_source)
    return archive_path


def content_text(content: Any) -> str:
    """Flatten provider message content into text for assertions."""
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            text = item.get('text') if isinstance(item, dict) else getattr(item, 'text', None)
            if text:
                parts.append(str(text))
        return ''.join(parts)
    return str(content)


def message_text(message: Any) -> str:
    """Flatten a provider message into text for assertions."""
    return content_text(getattr(message, 'content', None))


def model_input_texts(fake_requester: Any) -> list[list[str]]:
    """Return model-facing text for every fake LLM invocation."""
    payloads: list[list[str]] = []
    for payload in fake_requester._invoke_payloads:
        payloads.append([message_text(message) for message in payload['messages']])
    return payloads


def make_event(
    *,
    event_id: str,
    conversation_id: str,
    text: str,
    thread_id: str = 'e2e-local-agent-thread',
):
    """Build a Runner event envelope for Local Agent E2E probes."""
    from langbot.pkg.agent.runner.host_models import AgentEventEnvelope
    from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext
    from langbot_plugin.api.entities.builtin.runner.event import ActorContext, SubjectContext
    from langbot_plugin.api.entities.builtin.runner.input import AgentInput

    return AgentEventEnvelope(
        event_id=event_id,
        event_type='message.received',
        source='api',
        conversation_id=conversation_id,
        thread_id=thread_id,
        actor=ActorContext(actor_type='user', actor_id='user-001', actor_name='E2E User'),
        subject=SubjectContext(subject_type='chat', subject_id='chat-001'),
        input=AgentInput(text=text),
        delivery=DeliveryContext(surface='e2e', supports_streaming=False),
    )


def make_binding(
    *,
    binding_id: str = 'e2e-local-agent-binding',
    runner_config: dict[str, Any] | None = None,
    allowed_tool_names: list[str] | None = None,
    allowed_kb_uuids: list[str] | None = None,
):
    """Build a Local Agent binding with fake model access."""
    from langbot.pkg.agent.runner.host_models import (
        AgentBinding,
        BindingScope,
        DeliveryPolicy,
        ResourcePolicy,
        StatePolicy,
    )

    config = {
        'model': {'primary': FAKE_MODEL_UUID, 'fallbacks': []},
        'timeout': 60,
        'prompt': [{'role': 'system', 'content': 'You are a concise test assistant.'}],
        'knowledge-bases': [],
        'context-window-tokens': 8192,
        'context-reserve-tokens': 1024,
        'context-keep-recent-tokens': 1000,
        'context-summary-tokens': 500,
    }
    if runner_config:
        config.update(runner_config)

    return AgentBinding(
        binding_id=binding_id,
        scope=BindingScope(scope_type='global'),
        runner_id=LOCAL_RUNNER_ID,
        runner_config=config,
        resource_policy=ResourcePolicy(
            allowed_model_uuids=[FAKE_MODEL_UUID],
            allowed_tool_names=allowed_tool_names,
            allowed_kb_uuids=allowed_kb_uuids,
        ),
        state_policy=StatePolicy(enable_state=True, state_scopes=['conversation']),
        delivery_policy=DeliveryPolicy(enable_streaming=False, enable_reply=True),
    )


class FakeToolManager:
    """Deterministic tool manager used behind the real Host CALL_TOOL action."""

    def __init__(self):
        self.calls: list[dict[str, Any]] = []

    async def get_resolved_tool_catalog(
        self,
        context,
        bound_plugins=None,
        bound_mcp_servers=None,
        include_skill_authoring=True,
        include_mcp_resource_tools=False,
    ):
        assert context.workspace_uuid
        return [{'name': E2E_TOOL_NAME, 'source': 'native', 'source_id': None}]

    async def get_tool_schema(self, context, tool_name: str, source_ref=None):
        assert context.workspace_uuid
        assert source_ref == {'source': 'native', 'source_id': None}
        if tool_name != E2E_TOOL_NAME:
            return None, None
        return (
            'Lookup a deterministic E2E value.',
            {
                'type': 'object',
                'properties': {
                    'query': {'type': 'string'},
                },
                'required': ['query'],
            },
        )

    async def get_tool_detail(self, context, tool_name: str, source_ref=None):
        description, parameters = await self.get_tool_schema(context, tool_name, source_ref=source_ref)
        if parameters is None:
            return None
        return {'name': tool_name, 'description': description, 'parameters': parameters}

    async def execute_func_call(self, name: str, parameters: dict[str, Any], query: Any = None, source_ref=None):
        assert query.workspace_uuid
        assert source_ref == {'source': 'native', 'source_id': None}
        self.calls.append({'name': name, 'parameters': dict(parameters)})
        return {
            'value': f'tool-result:{parameters.get("query")}',
            'source': 'fake-tool-manager',
        }


def inject_fake_tools(ap, monkeypatch) -> FakeToolManager:
    """Keep the Host's OpenAI schema conversion and shutdown while recording lookup calls."""
    tools = FakeToolManager()
    for method in ('get_resolved_tool_catalog', 'get_tool_schema', 'get_tool_detail', 'execute_func_call'):
        monkeypatch.setattr(ap.tool_mgr, method, getattr(tools, method))
    return tools


class FakeKnowledgeBase:
    """Minimal KB object used behind the real Host RETRIEVE_KNOWLEDGE action."""

    def __init__(self, chunks=('RAG_SENTINEL Local Agent retrieved this deterministic chunk.',)):
        self.chunks = tuple(chunks)
        self.knowledge_base_entity = SimpleNamespace(kb_type='fake')
        self.retrieve_calls: list[dict[str, Any]] = []

    def get_uuid(self) -> str:
        return E2E_KB_UUID

    def get_name(self) -> str:
        return 'E2E Fake KB'

    async def retrieve(self, context, query_text: str, settings: dict[str, Any]):
        assert context.workspace_uuid
        self.retrieve_calls.append({'query_text': query_text, 'settings': settings})
        results = []
        for index, text in enumerate(self.chunks[: settings.get('top_k')], start=1):
            chunk = dict(content=text, metadata={'source': 'fake-kb'}, id=f'fake-kb-chunk-{index}', score=0.99)
            results.append(SimpleNamespace(**chunk, model_dump=lambda mode='json', data=chunk: dict(data)))
        return results


class FakeRagManager:
    """Deterministic RAG manager used by resource builder and retrieval action."""

    def __init__(self, kb: FakeKnowledgeBase):
        self.kb = kb
        self.knowledge_bases = {E2E_KB_UUID: kb}

    async def get_knowledge_base_by_uuid(self, context, kb_uuid: str):
        assert context.workspace_uuid
        if kb_uuid == E2E_KB_UUID:
            return self.kb
        return None


def inject_knowledge_base(ap, *chunks: str) -> FakeKnowledgeBase:
    """Serve ordered retrieval results through the Host. Pass no chunks for an empty result."""
    kb = FakeKnowledgeBase(chunks)
    ap.rag_mgr = FakeRagManager(kb)
    return kb


async def inject_llm_model(
    ap, api_requester=None, *, model_name=FAKE_MODEL_UUID, abilities=None, ephemeral_token=None
) -> Any:
    """Register a model backed by either the existing fake or an explicit requester."""
    import sqlalchemy

    from langbot.pkg.entity.persistence import model as persistence_model
    from langbot.pkg.provider.modelmgr import requester, token
    from tests.unit_tests.provider.conftest import FakeProviderAPIRequester

    execution_context = await ap.plugin_connector._current_execution_context()
    provider_entity = persistence_model.ModelProvider(
        uuid=FAKE_PROVIDER_UUID,
        workspace_uuid=execution_context.workspace_uuid,
        name='E2E Fake Provider',
        requester=api_requester.requester_cfg['requester_name'] if api_requester else 'fake-requester',
        base_url=api_requester.requester_cfg['base_url'] if api_requester else 'https://fake.invalid',
        api_keys=['fake-key'],
    )
    api_requester = api_requester or FakeProviderAPIRequester(ap, {'base_url': provider_entity.base_url})
    runtime_provider = requester.RuntimeProvider(
        execution_context=execution_context,
        provider_entity=provider_entity,
        # Live manual acceptance may use a secret only in runtime memory; the
        # disposable test DB deliberately keeps the existing placeholder key.
        token_mgr=token.TokenManager(
            name=provider_entity.uuid, tokens=[ephemeral_token] if ephemeral_token else provider_entity.api_keys
        ),
        requester=api_requester,
    )
    model_entity = persistence_model.LLMModel(
        uuid=FAKE_MODEL_UUID,
        workspace_uuid=execution_context.workspace_uuid,
        name=model_name,
        provider_uuid=provider_entity.uuid,
        abilities=abilities if abilities is not None else ['func_call'],
        context_length=8192,
        extra_args={},
    )
    runtime_model = requester.RuntimeLLMModel(
        model_entity=model_entity,
        execution_context=execution_context,
        provider=runtime_provider,
    )
    await ap.persistence_mgr.execute_async(
        sqlalchemy.insert(persistence_model.ModelProvider).values(
            uuid=provider_entity.uuid,
            workspace_uuid=provider_entity.workspace_uuid,
            name=provider_entity.name,
            requester=provider_entity.requester,
            base_url=provider_entity.base_url,
            api_keys=provider_entity.api_keys,
        )
    )
    await ap.persistence_mgr.execute_async(
        sqlalchemy.insert(persistence_model.LLMModel).values(
            uuid=model_entity.uuid,
            workspace_uuid=model_entity.workspace_uuid,
            name=model_entity.name,
            provider_uuid=model_entity.provider_uuid,
            abilities=model_entity.abilities,
            context_length=model_entity.context_length,
            extra_args=model_entity.extra_args,
        )
    )
    await ap.model_mgr.cache_provider(execution_context, runtime_provider)
    await ap.model_mgr.cache_llm_model(execution_context, runtime_model)
    return api_requester


async def inject_mock_llm(ap, backend, *, model_name='gpt-4o'):
    """Route LocalAgent through the real LiteLLM requester to a mock_llm HTTP server."""
    from langbot.pkg.provider.modelmgr.requesters.litellmchat import LiteLLMRequester

    requester = LiteLLMRequester(
        ap,
        {
            'requester_name': 'openai-chat-completions',
            'custom_llm_provider': 'openai',
            'base_url': backend.base_url,
        },
    )
    await requester.initialize()
    return await inject_llm_model(ap, requester, model_name=model_name)


async def run_turn(ap, event, binding) -> list[Any]:
    """Execute through the trusted Workspace context used by the real Host."""
    execution_context = await ap.plugin_connector._current_execution_context()
    return [
        message
        async for message in ap.agent_run_orchestrator.run(
            event,
            binding,
            adapter_context={'_execution_context': execution_context},
        )
    ]


def scripted_tool_call(
    tool_name: str = E2E_TOOL_NAME,
    *,
    call_id: str = 'call-e2e-lookup',
    query: str = 'alpha',
):
    """Build an assistant message requesting a deterministic tool call."""
    from langbot_plugin.api.entities.builtin.provider import message as provider_message

    return provider_message.Message(
        role='assistant',
        content='',
        tool_calls=[
            provider_message.ToolCall(
                id=call_id,
                type='function',
                function=provider_message.FunctionCall(
                    name=tool_name,
                    arguments=json.dumps({'query': query}, ensure_ascii=False),
                ),
            )
        ],
    )


async def _stop_app(ap, task):
    try:
        await ap.shutdown()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _boot_local_agent_app(tmpdir: Path):
    """Boot LangBot and wait until the Local Agent runner is discoverable."""
    from langbot.pkg.core import boot

    ap = await boot.make_app(asyncio.get_running_loop())
    run_task = asyncio.create_task(ap.run(), name='local-agent-e2e-app')
    try:
        await _wait_for_local_agent_runner(ap, tmpdir)
    except BaseException:
        # The caller has not received ap yet. Close it here so a boot failure
        # cannot reconnect after the probe restores the global transport mode.
        await _stop_app(ap, run_task)
        raise
    return ap, run_task


async def confirm_plugin_permissions(ap, execution_context, author: str, name: str):
    """Grant a plugin's declared permissions as a Workspace member would."""
    from langbot.pkg.api.application.plugin_permissions import auto_confirm_declared, permission_status
    from langbot.pkg.api.authz import Permission
    from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext

    _, setting = await ap.plugin_connector._setting_for_plugin(author, name)
    if not permission_status(ap, setting)['pending_confirmation']:
        return
    member = RequestContext(
        instance_uuid=execution_context.instance_uuid,
        placement_generation=execution_context.placement_generation,
        request_id='local-agent-e2e',
        auth_type='user-token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='local-agent-e2e'),
        workspace=WorkspaceContext(execution_context.workspace_uuid, None, None, frozenset(Permission)),
    )
    await auto_confirm_declared(ap, member, setting)


async def _wait_for_local_agent_runner(ap, tmpdir: Path):
    """Install and discover the runner on the application-owned connection."""
    from langbot_plugin.runtime.plugin.mgr import PluginInstallSource

    for _ in range(60):
        handler = getattr(ap.plugin_connector, 'handler', None)
        if handler is not None and ap.plugin_connector._runtime_available():
            await handler.ping()
            break
        await asyncio.sleep(1)
    else:
        runtime_stdout = (tmpdir / 'plugin-runtime.stdout.log').read_text(encoding='utf-8', errors='replace')
        runtime_stderr = (tmpdir / 'plugin-runtime.stderr.log').read_text(encoding='utf-8', errors='replace')
        raise AssertionError(
            f'Plugin runtime did not connect; tmpdir={tmpdir}\n'
            f'Runtime stdout:\n{runtime_stdout[-20_000:]}\n'
            f'Runtime stderr:\n{runtime_stderr[-20_000:]}'
        )

    execution_context = await ap.plugin_connector._current_execution_context()
    runners = await ap.runner_registry.list_runners(execution_context, use_cache=False)
    if not any(runner.id == LOCAL_RUNNER_ID for runner in runners):
        await ap.plugin_connector.install_plugin(
            PluginInstallSource.LOCAL,
            {'plugin_file': (tmpdir / 'langbot-local-agent.zip').read_bytes()},
        )
        await confirm_plugin_permissions(ap, execution_context, 'langbot-team', 'LocalAgent')

        for _ in range(60):
            runners = await ap.runner_registry.list_runners(execution_context, use_cache=False)
            if any(runner.id == LOCAL_RUNNER_ID for runner in runners):
                break
            await asyncio.sleep(1)
        else:
            raise AssertionError(f'{LOCAL_RUNNER_ID} was not discovered after installation')


@dataclass(frozen=True)
class LocalAgent:
    """A module's private Runtime and data. Each run boots and closes a fresh Core."""

    root: Path
    port: int
    config_path: Path

    @property
    def db_path(self) -> Path:
        return self.root / 'data' / 'langbot.db'

    def ledger(self):
        """Open the probe's SQLite database read-only and close it on context exit."""
        return closing(sqlite3.connect(self.db_path.as_uri() + '?mode=ro', uri=True))

    def run(self, probe):
        """Call an async probe(app) from a synchronous test and return its result."""
        from langbot.pkg.agent.runner import persistent_state_store
        from langbot.pkg.utils import platform as platform_utils

        async def execute():
            import sqlalchemy
            from langbot.pkg.entity.persistence import model

            ap, task = await _boot_local_agent_app(self.root)
            try:
                return await probe(ap)
            finally:
                try:
                    for table, key in ((model.LLMModel, FAKE_MODEL_UUID), (model.ModelProvider, FAKE_PROVIDER_UUID)):
                        await ap.persistence_mgr.execute_async(sqlalchemy.delete(table).where(table.uuid == key))
                finally:
                    await _stop_app(ap, task)

        # Source installs resolve data from the checkout. Restore process globals even if cleanup fails.
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(self.root)
            patch.setenv('LANGBOT_DATA_ROOT', str(self.root / 'data'))
            patch.setattr(platform_utils, 'standalone_runtime', True)
            patch.setattr(persistent_state_store, '_persistent_state_store', None)
            # Preserve pytest-asyncio's policy loop for other tests.
            with asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
                return runner.run(execute())


@pytest.fixture(scope='module')
def local_agent(unused_tcp_port_factory):
    """Start one real Plugin Runtime per test module, with an isolated SQLite database."""
    import yaml

    port, control_port, debug_port = (unused_tcp_port_factory() for _ in range(3))
    with tempfile.TemporaryDirectory(prefix='langbot_local_agent_e2e_') as directory:
        root = Path(directory)
        config_path = create_minimal_config(root, port=port)
        create_test_directories(root)
        config = yaml.safe_load(config_path.read_text(encoding='utf-8'))
        config['api']['global_api_key'] = 'e2e-local-agent-key'
        config['plugin'].update(
            enable=True, runtime_ws_url=f'ws://127.0.0.1:{control_port}/control/ws', enable_marketplace=False
        )
        config['box']['enabled'] = False
        config['system']['jwt']['secret'] = 'e2e-local-agent-secret-key'
        config_path.write_text(yaml.safe_dump(config, default_flow_style=False), encoding='utf-8')
        package_local_agent_plugin(root)
        with (
            (root / 'plugin-runtime.stdout.log').open('wb') as stdout,
            (root / 'plugin-runtime.stderr.log').open('wb') as stderr,
        ):
            proc = subprocess.Popen(
                [
                    sys.executable,
                    '-m',
                    'langbot_plugin.cli.__init__',
                    'rt',
                    '--ws-control-port',
                    str(control_port),
                    '--ws-debug-port',
                    str(debug_port),
                ],
                cwd=root,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            try:
                yield LocalAgent(root, port, config_path)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                # The Runtime seals its artifact and dependency directories read-only.
                for path in root.rglob('*'):
                    if path.is_dir() and not path.is_symlink():
                        path.chmod(path.stat().st_mode | stat.S_IWUSR)
