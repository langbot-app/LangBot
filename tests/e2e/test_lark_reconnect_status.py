import time

import pytest

from tests.e2e.utils.runner_runtime import init_and_auth


@pytest.mark.e2e
def test_unreachable_lark_ws_is_not_running_after_liveness_window(e2e_client):
    headers = {'Authorization': 'Bearer ' + init_and_auth(e2e_client)}
    prefix = '/api/v1/platform/bots'
    response = e2e_client.post(
        prefix,
        headers=headers,
        json={
            'name': 'Offline WS',
            'adapter': 'lark-omni',
            'enable': True,
            'adapter_config': {
                'app_id': 'local-app',
                'app_secret': 'local-only',
                'domain': 'custom',
                'custom_domain': 'http://127.0.0.1:1',
                'enable-webhook': False,
            },
        },
    ).json()
    assert response['code'] == 0, response
    path = f'{prefix}/{response["data"]["uuid"]}'
    try:
        time.sleep(40)
        runtime = e2e_client.get(path, headers=headers).json()['data']['bot']['adapter_runtime_values']
        assert runtime['status'] == 'retrying'
        assert runtime['last_error'] == 'connection lost'
    finally:
        assert e2e_client.delete(path, headers=headers).json()['code'] == 0
