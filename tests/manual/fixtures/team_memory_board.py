"""Requires isolated Core and offline Docker with python:3.12-alpine cached."""

import json
import os
import shutil
import time
from pathlib import Path
import zipfile

import pytest
import yaml

from tests.integration.api.test_plugin_permission_lifecycle import ROOT, package

TEAM = 'huanghuoguoguo/AgentTeam'
LTM = 'langbot-team/LongTermMemory'
PC = 'langbot-team/PowerContext'


CODEX = 'langbot-team/CodexAgent'


def install_probe(instance, tmp_path, install):
    probe = tmp_path / 'memory-runner.zip'
    package(probe, 'team-memory', '0.1.0', [], runner=True, gate=True)
    with zipfile.ZipFile(probe) as f:
        parts = {name: f.read(name) for name in f.namelist()}
    parts['components/runner/default.py'] = (ROOT / 'tests/manual/fixtures/team_memory_runner.py').read_bytes()
    manifest = yaml.safe_load(parts['manifest.yaml'])
    caps = ['sandbox', 'plugin_tools', 'knowledge.read']
    manifest['spec']['permissions']['capabilities'] = caps
    parts['manifest.yaml'] = yaml.safe_dump(manifest).encode()
    path = 'components/runner/default.yaml'
    runner = yaml.safe_load(parts[path])
    runner['spec']['capabilities'].update(tool_calling=True, knowledge_retrieval=True)
    runner['spec']['permissions'].update(tools=['detail', 'call'], knowledge_bases=['list', 'retrieve'])
    runner['spec']['config'] = [
        {
            'type': 'knowledge-base-multi-selector',
            'name': 'knowledge-bases',
            'default': [],
            'label': {'en_US': 'Knowledge'},
        }
    ]
    parts[path] = yaml.safe_dump(runner).encode()
    with zipfile.ZipFile(probe, 'w') as f:
        for name, content in parts.items():
            f.writestr(name, content)
    install(probe)
    assert instance.change('team-memory', [], confirm=True, capabilities=caps).status_code == 200


def codex_config(tmp_path, name, kb):
    workspace = tmp_path / ('isolated-' + name)
    workspace.mkdir(mode=0o700)
    return {
        'workspace': str(workspace),
        'model': 'gpt-6.3-astra',
        'location': 'local',
        'command': shutil.which('codex'),
        'reasoning-effort': 'low',
        'sandbox-mode': 'read-only',
        'approval-policy': 'never',
        'langbot-assets-enabled': True,
        'mcp-bridge-transport': 'stdio',
        'local-output-files-enabled': False,
        'advanced-settings': True,
        'reuse-session': False,
        'timeout': 145,
        'streaming': False,
        'env-json': json.dumps({'CODEX_HOME': str(Path.home() / '.codex')}),
        'args-json': json.dumps(
            [
                '--disable',
                'apps',
                '--disable',
                'hooks',
                '--disable',
                'shell_tool',
                '-c',
                'memories.use_memories=false',
                '-c',
                'memories.generate_memories=false',
                '-c',
                'mcp_servers.langbot_agent.tools.langbot_acquire_box.approval_mode="approve"',
                '-c',
                'mcp_servers.langbot_agent.tools.langbot_bind_box.approval_mode="approve"',
                '-c',
                'mcp_servers.langbot_agent.tools.langbot_call_tool.approval_mode="approve"',
            ]
        ),
        'knowledge-bases': [kb] if kb else [],
    }


def prepare_board(instance, backend, tmp_path, *, mock_llm):
    live = mock_llm is None
    if live and os.getenv('LANGBOT_TEAM_LIVE') != '1':
        raise RuntimeError('Real CLI use requires LANGBOT_TEAM_LIVE=1')
    pc = backend == PC
    memory_plugin = 'misc/PowerContext' if pc else 'KnowledgeEngine/LongTermMemory'
    write_tool, read_tool = ('powercontext_remember', 'powercontext_recall') if pc else ('remember', 'recall_memory')
    auto_key = 'auto_recall' if pc else 'auto_recall_enabled'

    def api(path, method='POST', **kwargs):
        r = instance.request('team-memory', method, '/api/v1/' + path, record=False, **kwargs)
        assert r.status_code == 200, (path, r.text[:800])
        return r.json()['data']

    def page(action='board', **body):
        return api(
            f'plugins/{TEAM}/page-api',
            json={
                'page_id': 'board',
                'endpoint': '/' + action,
                'method': 'GET' if action in ('board', 'agents') else 'POST',
                'body': body,
            },
        )

    def install(archive):
        with archive.open('rb') as f:
            task = api('plugins/install/local', files={'file': (archive.name, f, 'application/zip')})
        until = time.monotonic() + 90
        while time.monotonic() < until:
            info = api('system/tasks/' + str(task['task_id']), 'GET')['runtime']
            if info['done']:
                assert info['exception'] is None, str(info['exception'])[:500]
                return
            time.sleep(0.3)
        pytest.fail('installation timed out')

    packages = [(backend, memory_plugin), (TEAM, 'misc/AgentTeam')]
    if live:
        packages.insert(0, (CODEX, 'Runner/codex-agent'))
    else:
        install_probe(instance, tmp_path, install)
    permissions = {}
    configs = {}
    for identity, folder in packages:
        source = ROOT / 'plugins' / folder
        spec = yaml.safe_load((source / 'manifest.yaml').read_text())['spec']
        permissions[identity] = {k: spec['permissions'][k] for k in ['capabilities', 'workspace_operations']}
        if identity == CODEX:
            permissions[identity] = dict(
                workspace_operations=[], capabilities=['sandbox', 'plugin_tools', 'knowledge.read', 'mcp']
            )
        else:
            configs[identity] = {f['name']: f['default'] for f in spec['config'] if 'default' in f}
        dest = tmp_path / source.name
        shutil.copytree(source, dest, ignore=shutil.ignore_patterns('tests', '__pycache__', '.venv*', '.*cache*'))
        if identity == PC:
            # The isolated Runtime has no package index and already provides httpx.
            from importlib.metadata import version
            from packaging.requirements import Requirement

            requirements = dest / 'requirements.txt'
            lines = requirements.read_text().splitlines()
            assert all(
                Requirement(line).specifier.contains(version(Requirement(line).name)) for line in lines if line.strip()
            )
            requirements.write_text(''.join(line + '\n' for line in lines if not line.startswith('httpx')))
        install(Path(shutil.make_archive(str(dest), 'zip', dest)))
        api(f'plugins/{identity}/permissions', 'PUT', json={**permissions[identity], 'confirm': True})
    configs[TEAM]['delegated_plugin_tools'] = [backend + ':' + write_tool, backend + ':' + read_tool]
    configs[backend][auto_key] = False
    if pc:
        from urllib.parse import urlsplit

        url = os.environ['POWERCONTEXT_TEST_SERVER_URL']
        assert urlsplit(url).hostname == '127.0.0.1'
        configs[PC].update(server_url=url, capture_user_messages=False, capture_project_writes=not live)
    for identity, values in configs.items():
        for _ in range(60):
            if instance.request('ready', 'GET', f'/api/v1/plugins/{identity}/config', record=False).status_code == 200:
                break
            time.sleep(0.5)
        else:
            pytest.fail(f'{identity} configuration unavailable')
        api(f'plugins/{identity}/config', 'PUT', json=values)
    for _ in range(60):
        meta = api('operations/agent.metadata', json={})
        # Codex is an Agent Runner, so it is intentionally absent from event_processors.
        runner_id = (
            f'plugin:{CODEX}/default'
            if live
            else next((r['id'] for r in meta['event_processors'] if 'team-memory' in r['id']), None)
        )
        tools = {t['name'] for t in meta['host_tools']}
        if runner_id and {write_tool, read_tool, 'exec', 'agent_team_comment_task'} <= tools:
            break
        time.sleep(0.5)
    else:
        pytest.fail(str((runner_id, tools)))
    kb = None
    if not pc:
        if live:
            model = 'all-MiniLM-L6-v2'
            base_url = 'http://127.0.0.1:15989/ltm/v1'
        else:
            model = 'memory-test-embedding'
            base_url = mock_llm({model: {'kind': 'embedding', 'vector': [0.1, 0.2, 0.3]}}).base_url
        provider_id = api(
            'provider/providers',
            json={
                'name': 'Local fixture',
                'requester': 'openai-chat-completions',
                'api_keys': ['fixture-key'],
                'base_url': base_url,
            },
        )['uuid']
        embedding = api(
            'provider/models/embedding',
            json={'name': model, 'provider_uuid': provider_id, 'extra_args': {}},
        )['uuid']
        kb = api(
            'knowledge/bases',
            json={
                'name': 'Team memory',
                'knowledge_engine_plugin_id': LTM,
                'creation_settings': {
                    'embedding_model_uuid': embedding,
                    'isolation': 'session',
                    'retrieval_strategy': 'vector',
                },
            },
        )['uuid']
    for name, tool in [('Writer', write_tool), ('Reader', read_tool)]:
        api(
            'operations/agent.create',
            json={
                'agent_data': {
                    'name': name,
                    'config': {
                        'runner': {'id': runner_id},
                        'runner_config': {
                            runner_id: codex_config(tmp_path, name, kb)
                            if live
                            else {
                                'knowledge-bases': [kb] if kb else [],
                                'read_tool': read_tool,
                                'write_tool': write_tool,
                            }
                        },
                        'allowed_tools': ['exec', tool],
                    },
                }
            },
        )
    agents = {a['name']: a['id'] for a in page('agents')}
    roster = [{'role': name, 'id': agents[name]} for name in ('Writer', 'Reader')]
    board = page('team', name='Relay', revision=page()['revision'], members=roster, leader=agents['Writer'])
    team = board['teams'][0]['id']
    evidence = instance.directory / 'memory-receipts.jsonl'

    return api, page, agents, team, configs, permissions, runner_id, kb, evidence
