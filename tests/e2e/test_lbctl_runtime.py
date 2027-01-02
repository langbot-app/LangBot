"""Real TCP Core + lbctl + deterministic ACP peer, with Plugin Runtime disabled."""

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import httpx
import pytest
import yaml

from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories
from tests.e2e.utils.process_manager import LangBotProcess, find_project_root
from tests.e2e.utils.runner_runtime import free_port, init_and_auth, wait_for_runner

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not os.environ.get('LANGBOT_TEST_LBCTL'), reason='requires the paired lbctl binary'),
]
RUNNER = 'runtime:desk/opencode'
PEER = r"""
import json, os, sys, subprocess
from pathlib import Path

def send(**payload):
    print(json.dumps({'jsonrpc':'2.0',**payload}),flush=True)

def cli(*args):
    result=subprocess.run([os.environ['LBCTL_BIN'],'run',*args,'-o','json'],capture_output=True,timeout=15)
    if result.returncode:
        return 'failed-'+args[0]
    return result.stdout.decode()

for line in sys.stdin:
    req=json.loads(line)
    method=req['method']
    params=req['params']
    if method=='initialize':
        result={'protocolVersion':1,'agentCapabilities':{'loadSession':True}}
    elif method in ('session/new','session/load'):
        resumed=method=='session/load'
        remote = [s['name'] for s in params['mcpServers']]==['docs']
        result={'sessionId':'isolated-acp'}
    elif method=='session/prompt':
        prompt=params['prompt'][0]['text']
        check=[]
        if 'case-3915' in prompt and 'business-rule' in prompt:
            check.append('prompt')
        if 'LEAK_SENTINEL' not in os.environ and Path(os.environ['LBCTL_RUN_SKILL']).exists():
            check.append('isolated')
        if 'knowledge_bases' in cli('resources','list'):
            check.append('resources')
        if 'items' in cli('history','list'):
            check.append('history')
        send(id='request',method='session/request_permission',params={
            'sessionId':'isolated-acp','toolCall':{'title':'Synthetic approval'},
            'options':[{'kind':'allow_once','name':'Allow','optionId':'allow'}]})
        # A debug request has no live platform responder and cannot silently approve.
        if json.loads(sys.stdin.readline())['result']['outcome']['outcome']=='cancelled':
            check.append('cancelled')
        if remote:
            check.append('mcp')
        asset=cli('skill','read','edge-doc')
        if 'digest' in asset:
            path=Path(json.loads(asset)['data']['path'])/'SKILL.md'
            if 'skill-3915' in path.read_text() and not path.stat().st_mode & 0o222:
                check.append('skill')
        if cli('knowledge','read','--json','{"kb_id":"not-granted","document_id":"private"}').startswith('failed-'):
            check.append('denied')
        if resumed:
            check.append('resume')
        else:
            data=next(Path('.').glob('.lbctl-inbox-*/01-*')).read_bytes()
            if data==bytes(range(256))*5000:
                check.append('input')
            Path('report.bin').write_bytes(data[::-1])
            res=cli('output','upload','report.bin','--upload-id','roundtrip')
            if 'artifact_id' in res:
                check.append('output')
                f=json.loads(res)['data']['file']
                if 'delivered' in cli('reply','files',f['id']):
                    check.append('reply')
                if 'failed-reply' in cli('reply','files',f['id']):
                    check.append('no-duplicate')
        text='|'.join(check)
        send(method='session/update',params={'sessionId':'isolated-acp','update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':text}}})
        result={'stopReason':'end_turn'}
    else:
        raise ValueError(method)
    send(id=req['id'],result=result)
"""


def _data(response):
    if response.status_code != 200 or response.json()['code'] != 0:
        pytest.fail(f'{response.request.method} {response.request.url.path} returned {response.status_code}')
    return response.json()['data']


def _verify_two_turns(client, headers, runner, credential, root):
    _data(
        client.post(
            '/api/v1/skills',
            headers=headers,
            json={'name': 'edge-doc', 'instructions': 'skill-3915', 'description': 'fixture'},
        )
    )
    cfg = {
        'runner': {'id': runner},
        'runner_config': {
            runner: {
                'mcp-servers-json': json.dumps(
                    [{'type': 'http', 'name': 'docs', 'url': 'https://mcp.example.invalid/v1'}]
                ),
                'timeout': 30,
                'session-prompt': [{'role': 'system', 'content': 'business-rule'}],
            }
        },
        'allowed_platform_tools': ['event_reply'],
        'allowed_tools': [],
        'allowed_skills': ['edge-doc'],
    }
    identifier = _data(
        client.post(
            '/api/v1/agents',
            headers=headers,
            json={
                'name': 'Local test',
                'kind': 'agent',
                'supported_event_patterns': ['message.*'],
                'config': cfg,
            },
        )
    )['uuid']
    _data(
        client.put(
            f'/api/v1/artifacts/producers/agent/{identifier}/publication',
            headers=headers,
            json={'enabled': True},
        )
    )
    file = _data(
        client.post(
            '/api/v1/artifacts',
            headers=headers,
            files={'file': ('input.bin', bytes(range(256)) * 5000, 'application/octet-stream')},
        )
    )
    for ids, expected in [
        (
            [file['id']],
            'prompt|isolated|resources|history|cancelled|mcp|skill|denied|input|output|reply|no-duplicate',
        ),
        ([], 'prompt|isolated|resources|history|cancelled|mcp|skill|denied|resume'),
    ]:
        result = _data(
            client.post(
                f'/api/v1/agents/{identifier}/debug',
                headers=headers,
                json={'text': 'case-3915', 'conversation_id': 'edge-3915', 'artifact_ids': ids},
            )
        )
        assert result['final_text'] == expected
        assert credential not in json.dumps(result)
        assert 'lbr_' not in json.dumps(result)
        assert any(e['type'] == 'message.delta' for e in result['execution_events'])
    assert not list(root.rglob('.lbctl-inbox-*'))
    assert not list(root.rglob('SKILL.md'))
    assert next(root.rglob('report.bin')).read_bytes() == (bytes(range(256)) * 5000)[::-1]


@pytest.mark.parametrize('mode', ['local-trust', 'signed-catalog', 'paired', 'setup'])
def test_runtime_without_plugins(tmp_path, mode):
    signed = mode == 'signed-catalog'
    binary = Path(os.environ['LANGBOT_TEST_LBCTL']).resolve(strict=True)
    port = free_port()
    url = f'http://127.0.0.1:{port}'
    core_dir = tmp_path / 'core'
    config_path = create_minimal_config(core_dir, port=port)
    create_test_directories(core_dir)
    config = yaml.safe_load(config_path.read_text())
    config['api']['host'] = '127.0.0.1'
    config['system']['jwt']['secret'] = uuid.uuid4().hex
    config['plugin'].update(enable=False, enable_marketplace=False)
    config['box']['enabled'] = False
    config_path.write_text(yaml.safe_dump(config))
    root = tmp_path / 'work'
    root.mkdir()
    agent = tmp_path / 'opencode'
    agent.write_text('#!' + sys.executable + '\n' + PEER)
    agent.chmod(0o700)
    policy = tmp_path / 'policy.json'
    catalog = tmp_path / 'catalog'
    catalog.mkdir()
    local = {'root': str(root), 'executables': {'opencode': str(agent)}}
    if signed:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        signer = Ed25519PrivateKey.generate()
        local['public_keys'] = {'integration': base64.b64encode(signer.public_key().public_bytes_raw()).decode()}
        from scripts.build.sign_runtime_harnesses import build

        catalog = tmp_path / 'release'
        build(catalog, 'integration', signer, signer.public_key())
    if mode not in ('paired', 'setup'):
        policy.write_text(json.dumps(local))
    if mode == 'local-trust':
        subprocess.run(
            [binary, 'runtime', 'trust', 'opencode', '--policy', policy, '--yes'],
            check=True,
            capture_output=True,
            timeout=15,
        )
    coverage_config = os.environ.get('LANGBOT_TEST_LBCTL_COVERAGE_CONFIG')
    core = LangBotProcess(
        find_project_root(),
        core_dir,
        port=port,
        timeout=60,
        collect_coverage=bool(coverage_config),
        coverage_config=Path(coverage_config).resolve() if coverage_config else None,
        env_overrides={'LANGBOT_HARNESS_DIR': str(catalog)},
    )
    proc = None
    try:
        assert core.start()
        with httpx.Client(base_url=url, timeout=40, trust_env=False) as client:
            token = init_and_auth(client)
            headers = {'Authorization': 'Bearer ' + token}
            env = {**os.environ, 'LEAK_SENTINEL': 'must-not-reach-child'}
            if mode in ('paired', 'setup'):
                home = tmp_path / 'client'
                env.update(LANGBOT_HOME=str(home), PATH=str(tmp_path) + os.pathsep + os.environ['PATH'])
                root = home / 'paired' / 'default' / 'runtime-work'
            if mode == 'setup':
                env['PATH'] = str(tmp_path)
                args = ['setup', '--endpoint', url, '--no-browser', '--foreground']
            elif mode == 'paired':
                invite = _data(client.post('/api/v1/runtimes/pair', headers=headers, json={'name': 'My machine'}))
                credential = invite['code']
                runner = f'runtime:{invite["runtime_id"]}/opencode'
                args = ['runtime', 'pair', '--endpoint', url, '--code-stdin', '--approve', 'opencode']
            else:
                runner = RUNNER
                credential = _data(
                    client.post(
                        '/api/v1/apikeys', headers=headers, json={'name': 'fixture', 'scopes': ['runtime.operate']}
                    )
                )['key']['key']
                args = ['runtime', '--endpoint', url, '--runtime-id', 'desk', '--policy', policy, '--api-key-stdin']
            terminal = tmp_path / 'terminal'
            with terminal.open('wb') as output:
                proc = subprocess.Popen(
                    [binary, *args], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=output, env=env
                )
            if mode == 'setup':
                # The browser only gets the fragment, never the polling secret.
                prefix = url + '/home/runtimes/activate#'
                deadline = time.monotonic() + 15
                while prefix not in terminal.read_text():
                    assert proc.poll() is None and time.monotonic() < deadline
                    time.sleep(0.1)
                credential = terminal.read_text().split(prefix)[1].split()[0]
                verification = {'user_code': credential}
                api = '/api/v1/runtimes/device/'
                preview = _data(client.post(api + 'inspect', headers=headers, json=verification))
                assert preview['display_code'] in terminal.read_text()
                assert 'programs' not in preview
                decision = {**verification, 'approve': True}
                node = _data(client.post(api + 'confirm', headers=headers, json=decision))['runtime_id']
                runner = f'runtime:{node}/opencode'
            else:
                proc.stdin.write((credential + '\n').encode())
            proc.stdin.close()
            assert runner in wait_for_runner(client, token, timeout=20, runner_id=runner)
            _verify_two_turns(client, headers, runner, credential, root)
            if mode in ('paired', 'setup'):
                assert 'lbd_' not in terminal.read_text()
                assert not policy.exists()
                (device,) = _data(client.get('/api/v1/runtimes', headers=headers))['items']
                assert device['mine'] and not device['shared'] and device['online']
                assert device['harnesses'] == ['opencode'] and device['agents'][0]['name'] == 'Local test'
                assert 'lbd_' not in json.dumps(device)
            assert proc.poll() is None
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        assert core.stop(timeout=30 if coverage_config else 5)


def test_all_reviewed_specs_match_cli_and_reject_unsigned_replacements(tmp_path):
    """Exercise the real Go verifier without launching any of the advertised programs."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from scripts.build.sign_runtime_harnesses import build
    from langbot.pkg.entity.runtime_harness import builtin_harnesses

    binary = Path(os.environ['LANGBOT_TEST_LBCTL']).resolve(strict=True)
    release = tmp_path / 'catalog'
    signer = Ed25519PrivateKey.generate()
    build(release, 'qa', signer, signer.public_key())
    policy = tmp_path / 'policy.json'
    specs = builtin_harnesses()
    root = tmp_path / 'work'
    root.mkdir()
    policy.write_text(
        json.dumps(
            {
                'root': str(root),
                'executables': {s.command: str(binary) for s in specs.values()},
                'public_keys': {'qa': base64.b64encode(signer.public_key().public_bytes_raw()).decode()},
            }
        )
    )
    env = {**os.environ, 'LBCTL_NO_UPDATE_CHECK': '1', 'LANGBOT_TELEMETRY': '0'}

    def review(name, *args):
        result = subprocess.run(
            [binary, 'runtime', 'trust', name, '--policy', policy, '-o', 'json', *args],
            capture_output=True,
            timeout=15,
            env=env,
        )
        assert result.returncode == 0
        return json.loads(result.stdout)['data']

    for name in specs:
        plain = review(name)
        signed = review(name, '--spec', release / (name + '.json'), '--yes')
        assert plain['digest'] == signed['digest']
        assert signed['harness']['signature']['key_id'] == 'qa'
        assert name not in (json.loads(policy.read_text()).get('trusted') or {})


@pytest.mark.skipif(sys.platform == 'win32', reason='native venv symlink and executable fixture use POSIX')
def test_native_runtime_lifecycle(tmp_path):
    """Exercise the actual lbctl supervisor with the same Core environment used by the paired suite."""
    binary = Path(os.environ['LANGBOT_TEST_LBCTL']).resolve(strict=True)
    instance = tmp_path / 'instance'
    port = free_port()
    config_path = create_minimal_config(instance, port=port)
    create_test_directories(instance)
    config = yaml.safe_load(config_path.read_text())
    credential = 'lbg_' + uuid.uuid4().hex
    config['api'].update(host='127.0.0.1', global_api_key=credential)
    config['system']['jwt']['secret'] = uuid.uuid4().hex
    config['plugin'].update(enable=False, enable_marketplace=False)
    config['box']['enabled'] = False
    config_path.write_text(yaml.safe_dump(config))
    (instance / '.lbctl-managed').write_text('lbctl-managed')
    key = instance / '.api-key'
    key.write_text(credential)
    key.chmod(0o600)
    record = {
        'schema_version': 1,
        'managed_by': 'lbctl-managed',
        'driver': 'native',
        'core_version': 'v4.11.7',
        'port': port,
        'native_debug_port': free_port(),
        'endpoint': 'https://unused.invalid',
        'data_dir': str(instance / 'data'),
    }
    (instance / 'deployment.yaml').write_text(yaml.safe_dump(record))
    venv = instance / 'venvs' / record['core_version']
    venv.parent.mkdir()
    venv.symlink_to(sys.prefix, target_is_directory=True)
    catalog = tmp_path / 'catalog'
    catalog.mkdir()
    agent = tmp_path / 'opencode'
    agent.write_text('#!' + sys.executable + '\n' + PEER)
    agent.chmod(0o700)
    runner = 'runtime:local/opencode'
    env = dict(
        os.environ,
        PATH=str(tmp_path) + os.pathsep + os.environ['PATH'],
        LANGBOT_HARNESS_DIR=str(catalog),
        LBCTL_NO_UPDATE_CHECK='1',
        LEAK_SENTINEL='do-not-inherit',
    )

    def local(*args):
        result = subprocess.run(
            [binary, 'runtime', *args, '--dir', instance, '-o', 'json'],
            check=True,
            capture_output=True,
            timeout=15,
            env=env,
        )
        assert credential.encode() not in result.stdout + result.stderr
        return json.loads(result.stdout)['data']

    for restart in (False, True):
        proc = subprocess.Popen([binary, '_native-run', instance], env=env)
        try:
            with httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=30, trust_env=False) as client:
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    assert proc.poll() is None, 'Native supervisor stopped before Core was ready'
                    try:
                        if client.get('/api/v1/system/info').status_code == 200:
                            break
                    except httpx.ConnectError:
                        pass
                    time.sleep(0.25)
                else:
                    pytest.fail('Native Core did not start')
                token = init_and_auth(client)
                rows = local('local')['harnesses']
                program = next(row for row in rows if row['id'] == 'opencode')
                assert Path(program['detected']).samefile(agent)
                assert program['approved'] is restart
                if not restart:
                    assert not local('trust', 'opencode')['saved']
                    assert runner not in wait_for_runner(client, token, timeout=1, runner_id=runner)
                    assert local('trust', 'opencode', '--yes')['saved']
                assert runner in wait_for_runner(client, token, timeout=35, runner_id=runner)
                if not restart:
                    _verify_two_turns(
                        client, {'Authorization': 'Bearer ' + token}, runner, credential, instance / 'runtime-work'
                    )
                else:
                    assert local('revoke', 'opencode', '--yes')['saved']
                    deadline = time.monotonic() + 10
                    while runner in wait_for_runner(client, token, timeout=0.2, runner_id='missing'):
                        assert time.monotonic() < deadline, 'Revocation did not detach the local runtime'
                    assert proc.poll() is None
        finally:
            (instance / 'native.stop').touch()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=10)
        assert proc.returncode == 0
        assert not (instance / 'native.pid').exists()
    assert credential not in (instance / 'logs' / 'langbot.log').read_text(errors='replace')
