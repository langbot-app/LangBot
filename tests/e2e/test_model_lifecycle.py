"""Verify model writes and fresh reads through the real HTTP API and SQLite."""

import sqlite3
from contextlib import closing

import pytest

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize(('method', 'suffix'), [('POST', ''), ('PUT', '/missing'), ('POST', '/missing/test')])
@pytest.mark.parametrize('payload', ['null', '[]', '"model"'])
def test_llm_routes_require_json_objects(e2e_client, e2e_headers, method, suffix, payload):
    response = e2e_client.request(
        method,
        f'/api/v1/provider/models/llm{suffix}',
        headers={**e2e_headers, 'Content-Type': 'application/json'},
        content=payload,
    )
    assert response.status_code == 400, response.text


def test_model_lifecycle_without_ability_flags(e2e_client, e2e_headers, e2e_db_path):
    providers = '/api/v1/provider/providers'
    models = '/api/v1/provider/models/llm'
    removed = {'abilities', 'llm_abilities'}

    def api(method, path, **kwargs):
        response = e2e_client.request(method, path, headers=e2e_headers, **kwargs)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result['code'] == 0, result
        return result.get('data')

    provider = api(
        'POST',
        providers,
        json={
            'name': 'Model roundtrip',
            'requester': 'openai-chat-completions',
            'base_url': 'https://example.invalid/v1',
            'api_keys': ['fixture'],
        },
    )['uuid']
    model_ids = []
    try:
        fields = {
            'name': 'local-alias',
            'provider_uuid': provider,
            'reasoning_config': {'level': 'provider_default'},
            'context_length': 32000,
            'extra_args': {'temperature': 0.3},
        }
        model_id = api('POST', models, json=fields)['uuid']
        model_ids.append(model_id)
        detail = f'{models}/{model_id}'

        def check(model, expected):
            assert removed.isdisjoint(model)
            assert {key: model[key] for key in expected} == expected

        check(api('GET', detail)['model'], fields)
        # The edit dialog tests an unsaved configuration with the provider inlined.
        response = e2e_client.post(
            f'{models}/_/test',
            headers=e2e_headers,
            json={
                **fields,
                'provider': {
                    'uuid': provider,
                    'requester': 'openai-chat-completions',
                    'base_url': 'https://example.invalid/v1',
                    'api_keys': ['fixture'],
                },
                'reasoning_config': {'level': 'high'},
            },
        )
        assert response.status_code == 400, response.text
        assert response.json()['code'] == 'model_test_failed'
        assert 'local-alias' in response.json()['msg'] and 'provider_default' in response.json()['msg']
        check(api('GET', detail)['model'], fields)
        fields['context_length'] = 16000
        api('PUT', detail, json={'context_length': fields['context_length']})
        saved = api('GET', detail)['model']
        check(saved, fields)
        for path in (models, f'{models}?provider_uuid={provider}'):
            check(next(item for item in api('GET', path)['models'] if item['uuid'] == model_id), fields)

        # Replay only portable settings. Workspace identifiers and provider secrets stay local.
        copied = {key: saved[key] for key in fields}
        copied['name'] = 'local-alias-copy'
        copy_id = api('POST', models, json=copied)['uuid']
        model_ids.append(copy_id)
        assert copy_id != model_id
        check(api('GET', f'{models}/{copy_id}')['model'], copied)
        check(api('GET', detail)['model'], fields)
        with closing(sqlite3.connect(e2e_db_path)) as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(llm_models)')}
            assert 'context_length' in columns and removed.isdisjoint(columns)
            assert db.execute('SELECT context_length FROM llm_models WHERE uuid = ?', (model_id,)).fetchone() == (
                16000,
            )
    finally:
        for model_id in model_ids:
            api('DELETE', f'{models}/{model_id}')
        api('DELETE', f'{providers}/{provider}')
