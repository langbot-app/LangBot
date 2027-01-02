"""Opt-in offline upgrade from the pre-retirement checkout (no Marketplace)."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import time
from threading import Event

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
import yaml

from langbot.pkg.persistence.alembic_runner import get_alembic_current, get_alembic_head, run_alembic_downgrade
from langbot.pkg.persistence.postgresql_url import normalize_asyncpg_url
from langbot.pkg.persistence.retire_agentic_rag import LOCAL, migrate
from tests.e2e.test_external_runners_protocol_e2e import api, create_route
from tests.e2e.utils.http_bot import send_bot_text
from tests.e2e.utils.local_agent import package_local_agent_plugin
from tests.e2e.utils.runner_runtime import (
    LangBotProcess,
    find_project_root,
    init_and_auth,
    install_plugin,
    start_plugin_runtime,
    wait_for_runner,
)

pytestmark = pytest.mark.e2e


@pytest.mark.skipif(not os.getenv('LANGBOT_LEGACY_ROOT'), reason='requires a trusted pre-retirement checkout')
def test_installed_upgrade(
    mock_llm, runner_e2e_config_path, runner_runtime_ports, runner_e2e_port, runner_e2e_tmpdir, tmp_path, monkeypatch
):
    monkeypatch.setenv('LITELLM_LOCAL_MODEL_COST_MAP', 'True')
    legacy = Path(os.environ['LANGBOT_LEGACY_ROOT']).resolve()
    work = runner_e2e_tmpdir
    config = yaml.safe_load(runner_e2e_config_path.read_text())
    config['vdb']['use'] = 'none'
    config['system']['jwt']['secret'] = 'local-upgrade-fixture-only-4180-ephemeral'
    runner_e2e_config_path.write_text(yaml.safe_dump(config))
    database = config['database']
    url = (
        normalize_asyncpg_url(sa.make_url(database['postgresql']['url']))
        if database['use'] == 'postgresql'
        else sa.URL.create('sqlite+aiosqlite', database=database['sqlite']['path'])
    )

    async def read(statement, params):
        engine = create_async_engine(url, hide_parameters=True)
        try:
            async with engine.connect() as conn:
                return [tuple(row) for row in await conn.execute(sa.text(statement), params)]
        finally:
            await engine.dispose()

    def rows(statement, **params):
        return asyncio.run(read(statement, params))

    if database['use'] == 'postgresql':
        assert rows("SELECT count(*) FROM pg_tables WHERE schemaname='public'") == [(0,)], 'use an empty test database'
    print('database', database['use'])

    @contextmanager
    def start(root, phase):
        monkeypatch.setenv('PYTHONPATH', str(root / 'sdk/src'))
        with start_plugin_runtime(work, runner_runtime_ports, log_prefix=f'{phase}-plugin-runtime'):
            proc = LangBotProcess(
                root, work, runner_e2e_port, timeout=180, collect_coverage=False, cli_args=['--standalone-runtime']
            )
            try:
                assert proc.start()
                with httpx.Client(
                    base_url=f'http://127.0.0.1:{runner_e2e_port}', timeout=120, trust_env=False
                ) as client:
                    token = init_and_auth(client)
                    client.headers['Authorization'] = f'Bearer {token}'
                    yield client, token
            finally:
                proc.stop()
                for log in work.glob('langbot.*.log'):
                    log.rename(work / f'{phase}-{log.name}')

    def state():
        return {
            table: rows(f'SELECT * FROM {table} ORDER BY 1')
            for table in ('knowledge_bases', 'knowledge_base_files', 'knowledge_text_chunks')
        }

    def installation_state():
        result = {}
        for name, installation, enabled, grants, info in rows(
            'SELECT plugin_name,installation_uuid,enabled,permission_grants,install_info FROM plugin_settings'
        ):
            if isinstance(info, str):
                info = json.loads(info)
            assert name not in result
            result[name] = (installation, enabled, grants, info['_manifest']['metadata']['version'])
        return result

    async def cutover(action):
        engine = create_async_engine(url, hide_parameters=True)
        try:
            async with engine.begin() as conn:
                report = await migrate(conn, workspace, action)
                print(action, report['status'], report['manual'])
                if report['status'] == 'blocked' and action == 'rollback':
                    assert 'drain unfinished runs' in report['manual']
                return report['status']
        finally:
            await engine.dispose()

    def step(tool, action):
        return {'tool_calls': [{'name': tool, 'arguments': {'action': action, 'query_text': 'depot', 'kb_id': kb}}]}

    async def schema_revision(restore=None, *, expect_flags):
        engine = create_async_engine(url, hide_parameters=True)
        try:
            if restore is not None:
                await run_alembic_downgrade(engine, restore)
            async with engine.connect() as conn:
                columns = await conn.run_sync(lambda sync: sa.inspect(sync).get_columns('llm_models'))
                assert ('abilities' in {column['name'] for column in columns}) is expect_flags
            return await get_alembic_current(engine)
        finally:
            await engine.dispose()

    with start(legacy, 'legacy') as (client, token):
        legacy_revision = asyncio.run(schema_revision(expect_flags=True))
        assert legacy_revision
        for path in ('Runner/LocalAgent', 'KnowledgeEngine/LangRAG', 'misc/AgenticRAG'):
            source = legacy / 'plugins' / path
            folder = tmp_path / source.name
            shutil.copytree(source, folder, ignore=shutil.ignore_patterns('.venv*', '__pycache__', '.*cache*'))
            archive = Path(shutil.make_archive(str(folder), 'zip', folder))
            install_plugin(client, token, archive, 'langbot-team/' + source.name)
            if path == 'Runner/LocalAgent':
                assert LOCAL in wait_for_runner(client, token, runner_id=LOCAL)
            else:
                endpoint, key, expected = (
                    ('tools', 'name', 'query_knowledge')
                    if path.startswith('misc/')
                    else ('knowledge/engines', 'plugin_id', 'langbot-team/LangRAG')
                )
                deadline = time.monotonic() + 60
                while not any(
                    item[key] == expected for item in api(client.get('/api/v1/' + endpoint))[endpoint.split('/')[-1]]
                ):
                    assert time.monotonic() < deadline
                    time.sleep(0.25)

        def post(path, **data):
            return api(client.post('/api/v1/' + path, json=data))

        kb = post('knowledge/bases', name='Policy', knowledge_engine_plugin_id='langbot-team/LangRAG')['uuid']
        post(f'knowledge/bases/{kb}/documents', name='code.md', markdown='depot code QF824')
        backend = mock_llm(
            {
                'support': {
                    'steps': [
                        step('query_knowledge', 'query'),
                        {'expect_tool_output': 'QF824', 'content': 'OLD_OK'},
                    ]
                }
            }
        )
        provider = post(
            'provider/providers',
            name='Fixture',
            requester='openai-chat-completions',
            base_url=backend.base_url,
            api_keys=['fixture'],
        )['uuid']
        # This is the pre-upgrade API. Back up the original flags before the
        # candidate drops the column, including the fallback without tool support.
        model = post('provider/models/llm', name='support', provider_uuid=provider, abilities=['func_call'])['uuid']
        backup = post('provider/models/llm', name='backup', provider_uuid=provider, abilities=[])['uuid']

        def model_flags():
            return {
                key: json.loads(value) if isinstance(value, str) else value
                for key, value in rows('SELECT uuid, abilities FROM llm_models WHERE provider_uuid=:p', p=provider)
            }

        flags = model_flags()
        assert flags == {model: ['func_call'], backup: []}
        bot = create_route(
            client,
            'upgrade',
            LOCAL,
            {
                'model': {'primary': model, 'fallbacks': [backup]},
                'knowledge-bases': [kb],
                'box-enabled': False,
                'enable-all-tools': False,
                'tools': ['query_knowledge'],
            },
        )

        def ask(turn):
            reply = send_bot_text(client, bot, 'depot?', session_id='same', secret='fixture-signature')
            deadline = time.monotonic() + 20
            while True:
                states = rows('SELECT status FROM agent_run ORDER BY id')
                if states == [('completed',)] * turn:
                    return json.dumps(reply)
                assert time.monotonic() < deadline, (states, [r.get('error') for r in backend.records()])
                time.sleep(0.1)

        def retrieval_count():
            snapshot = post(
                'plugins/langbot-team/LangRAG/page-api', page_id='observability', endpoint='/snapshot', method='GET'
            )
            return len(snapshot['recent']['retrieval'])

        assert 'OLD_OK' in ask(1)
        assert retrieval_count() == 1
        workspace = rows('SELECT workspace_uuid FROM bots WHERE uuid=:bot', bot=bot)[0][0]
        original = installation_state()
        assert original['LocalAgent'][-1] == '0.2.23' and original['AgenticRAG'][-1] == '0.1.8'
        original_chat = rows('SELECT config, extensions_preferences FROM legacy_pipelines')
        original_routes = rows('SELECT event_bindings, message_policy FROM bots')
        assert asyncio.run(cutover('preview')) == 'blocked'
        install_plugin(client, token, package_local_agent_plugin(tmp_path), LOCAL)
    before = state()
    assert all(before.values())
    replacement = installation_state()
    assert replacement['LocalAgent'][-1] == '0.2.24'
    assert replacement.keys() == original.keys()
    assert all(original[k][:3] == replacement[k][:3] for k in original)
    assert asyncio.run(cutover('apply')) == 'applied'
    assert asyncio.run(cutover('apply')) == 'already applied'
    assert before == state()
    migrated = installation_state()
    assert migrated == {**replacement, 'AgenticRAG': (original['AgenticRAG'][0], False, *original['AgenticRAG'][2:])}
    assert original_routes == rows('SELECT event_bindings, message_policy FROM bots')
    with start(find_project_root(), 'candidate') as (client, token):
        assert asyncio.run(schema_revision(expect_flags=False)) == get_alembic_head()
        for key in flags:
            saved = api(client.get(f'/api/v1/provider/models/llm/{key}'))['model']
            assert saved['uuid'] == key and 'abilities' not in saved and 'llm_abilities' not in saved
        assert LOCAL in wait_for_runner(client, token, runner_id=LOCAL)
        deadline = time.monotonic() + 60
        while not any(
            entry['plugin_id'] == 'langbot-team/LangRAG'
            for entry in api(client.get('/api/v1/knowledge/engines'))['engines']
        ):
            assert time.monotonic() < deadline
            time.sleep(0.25)
        before_search = retrieval_count()
        backend.scenarios['support']['steps'] = [
            step('knowledge', 'search'),
            {'expect_tool_output': 'QF824', 'content': 'NEW_OK'},
        ]
        assert 'NEW_OK' in ask(2)
        run_id, snapshot = rows('SELECT run_id, authorization_json FROM agent_run ORDER BY id DESC LIMIT 1')[0]
        tools = json.loads(snapshot)['resources']['tools']
        assert [(t['source'], t['source_id']) for t in tools if t['tool_name'] == 'knowledge'] == [
            ('knowledge', 'knowledge')
        ]
        events = rows(
            "SELECT data_json FROM agent_run_event WHERE type='tool.call.completed' AND run_id=:run_id", run_id=run_id
        )
        assert [json.loads(data)['result'] for (data,) in events] == [{'action': 'search', 'count': 1, 'failed': False}]
        assert retrieval_count() == before_search + 1
        requests = [r['request'] for r in backend.records(expected=4)]
        assert len(requests) == 4
        assert 'OLD_OK' in json.dumps(requests[2]['messages'])
        assert [t['function']['name'] for t in requests[2]['tools']].count('knowledge') == 1
        assert all(t['function']['name'] != 'query_knowledge' for t in requests[2]['tools'])
        assert 'Prefer the `knowledge`' in json.dumps(requests[2]['messages'])
        backend.scenarios['backup'] = backend.scenarios['support']
        backend.scenarios['support'] = {'status': 401, 'steps': [{'content': 'unreachable'}]}
        assert 'NEW_OK' in ask(3)
        attempts = [r['request'] for r in backend.records()[4:]]
        assert attempts[0]['model'] == 'support'
        assert attempts[-1]['model'] == 'backup'
        assert all(sum(t['function']['name'] == 'knowledge' for t in request['tools']) == 1 for request in attempts)
        assert retrieval_count() == before_search + 2
        backend.scenarios['support'] = {'steps': [{'content': 'NO_SEARCH'}]}
        # Hold the actual model request after the run has frozen its resources.
        entered, release = Event(), Event()
        control = backend.fault_controls

        def hold_request(*args, **kwargs):
            entered.set()
            assert release.wait(30)
            return control(*args, **kwargs)

        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
            patch.setattr(backend, 'fault_controls', hold_request)
            reply = pool.submit(ask, 4)
            try:
                assert entered.wait(20)
                frozen = rows("SELECT authorization_json FROM agent_run WHERE status='running'")
                assert len(frozen) == 1
                assert asyncio.run(cutover('rollback')) == 'blocked'
                assert frozen == rows("SELECT authorization_json FROM agent_run WHERE status='running'")
                assert migrated == installation_state()
            finally:
                release.set()
            assert 'NO_SEARCH' in reply.result(timeout=30)
        assert retrieval_count() == before_search + 2
        assert rows("SELECT enabled FROM plugin_settings WHERE plugin_name='AgenticRAG'") == [(False,)]
    assert state() == before
    assert asyncio.run(cutover('rollback')) == 'rolled back'
    assert asyncio.run(cutover('rollback')) == 'nothing to restore'
    assert state() == before
    assert original_chat == rows('SELECT config, extensions_preferences FROM legacy_pipelines')
    assert original_routes == rows('SELECT event_bindings, message_policy FROM bots')
    # The knowledge migration restores business state. Before starting the
    # old binary, also undo any schema revisions it cannot recognize.
    assert asyncio.run(schema_revision(legacy_revision, expect_flags=True)) == legacy_revision
    assert model_flags() == {model: [], backup: []}

    async def restore_legacy_flags():
        engine = create_async_engine(url, hide_parameters=True)
        try:
            async with engine.begin() as conn:
                models = sa.table('llm_models', sa.column('uuid'), sa.column('abilities', sa.JSON))
                for key, value in flags.items():
                    await conn.execute(models.update().where(models.c.uuid == key).values(abilities=value))
        finally:
            await engine.dispose()

    asyncio.run(restore_legacy_flags())
    assert model_flags() == flags
    with start(legacy, 'rollback') as (client, token):
        install_plugin(client, token, tmp_path / 'LocalAgent.zip', LOCAL)
        assert LOCAL in wait_for_runner(client, token, runner_id=LOCAL)
        deadline = time.monotonic() + 60
        while not any(t['name'] == 'query_knowledge' for t in api(client.get('/api/v1/tools'))['tools']):
            assert time.monotonic() < deadline
            time.sleep(0.25)
        backend.scenarios['support'] = {
            'steps': [step('query_knowledge', 'query'), {'expect_tool_output': 'QF824', 'content': 'ROLLBACK_OK'}]
        }
        before_restore = retrieval_count()
        assert 'ROLLBACK_OK' in ask(5)
        assert retrieval_count() == before_restore + 1
        restored = backend.records()[-2]['request']
        assert 'NO_SEARCH' in json.dumps(restored['messages'])
        names = [t['function']['name'] for t in restored['tools']]
        assert names.count('query_knowledge') == 1 and 'knowledge' not in names
        assert rows("SELECT enabled FROM plugin_settings WHERE plugin_name='AgenticRAG'") == [(True,)]
        assert rows("SELECT count(distinct conversation_id),count(*) FROM agent_run WHERE status='completed'") == [
            (1, 5)
        ]
        assert state() == before
        assert installation_state() == original
        print('restored', {key: len(value) for key, value in before.items()})
