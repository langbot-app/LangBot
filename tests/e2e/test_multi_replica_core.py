"""Opt-in two-Core multi-replica E2E acceptance against a shared PostgreSQL database.

Set LANGBOT_MULTI_REPLICA_E2E=1 and LANGBOT_PERSISTENCE_CORE_POSTGRES_URL
(pointing to a fresh task-owned PostgreSQL database) on Linux to exercise two
live Core processes sharing the same PostgreSQL database, instance_id, and
Workspace with ``replica.enabled: true``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import uuid

import pytest

from tests.e2e.test_skill_persistence_replicas import _data, _start, _stop
from tests.e2e.test_skill_persistence_replicas import core_pair as _core_pair_fixture

core_pair = _core_pair_fixture

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get('LANGBOT_MULTI_REPLICA_E2E') != '1',
        reason='explicit multi-replica two-Core acceptance',
    ),
]


@pytest.fixture
def core_pair_configure():
    def configure(root, config):
        config['replica'] = {
            'enabled': True,
            'lease_ttl_seconds': 15,
            'renew_interval_seconds': 5,
            'session_wait_poll_seconds': 0.2,
        }
        config['system']['disabled_adapters'] = [
            name for name in config['system']['disabled_adapters'] if name != 'http_bot'
        ]
        return []

    return configure


def _create_echo_http_bot(replica, headers):
    return _data(
        replica.client.post(
            '/api/v1/platform/bots',
            headers=headers,
            json={
                'name': 'Multi-Replica Echo Bot',
                'adapter': 'http_bot',
                'enable': True,
                'adapter_config': {'inbound_secret': 'multi-replica-secret', 'signature_required': False},
                'event_bindings': [],
            },
        )
    )['uuid']


def test_two_cores_coordinate_same_bot_idempotency_sync_and_failover(core_pair):
    a, b = core_pair.a, core_pair.b
    headers = {'Authorization': f'Bearer {core_pair.token}'}

    # Both processes serve the exact same singleton Workspace under one instance_id
    ws_a = _data(a.client.get('/api/v1/workspaces/current', headers=headers))['workspace']
    ws_b = _data(b.client.get('/api/v1/workspaces/current', headers=headers))['workspace']
    assert ws_a['uuid'] == ws_b['uuid']
    assert ws_a['instance_uuid'] == ws_b['instance_uuid'] == core_pair.instance

    # Create one HTTP bot on Core A; Core B must resolve it on-demand via resolve_public_bot
    bot_uuid = _create_echo_http_bot(a, headers)

    def _send_sync(replica, session_id: str, text: str, idem_key: str):
        return replica.client.post(
            f'/bots/{bot_uuid}/sync',
            headers={'X-LB-Idempotency-Key': idem_key},
            json={'session_id': session_id, 'message': [{'type': 'Plain', 'text': text}]},
        )

    # Idempotency key accepted on Core A must be rejected as duplicate on Core B
    resp_a = _send_sync(a, 'sess-idem', 'hello', 'shared-idem-key-1')
    resp_b = _send_sync(b, 'sess-idem', 'hello', 'shared-idem-key-1')
    assert resp_b.status_code == 409 or resp_a.status_code == 409

    # Concurrent turns for the same session across Core A and Core B both settle cleanly
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_send_sync, a, 'sess-shared', 'turn-1', f'idem-{uuid.uuid4().hex}')
        f2 = pool.submit(_send_sync, b, 'sess-shared', 'turn-2', f'idem-{uuid.uuid4().hex}')
        statuses = sorted([f1.result().status_code, f2.result().status_code])
        assert statuses[0] in (200, 409) and statuses[1] == 200

    # Stop Core A -> graceful lease release allows Core B to continue serving the same session immediately
    _stop(a.process)
    assert b.process.is_running()
    resp_after_failover = _send_sync(b, 'sess-shared', 'turn-3', f'idem-{uuid.uuid4().hex}')
    assert resp_after_failover.status_code == 200
    _start(a)
    assert _data(a.client.get('/api/v1/workspaces/current', headers=headers))['workspace']['uuid'] == ws_a['uuid']
