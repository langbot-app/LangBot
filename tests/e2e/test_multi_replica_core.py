"""Opt-in two-Core multi-replica E2E acceptance against a shared PostgreSQL database.

Set LANGBOT_MULTI_REPLICA_E2E=1 and LANGBOT_PERSISTENCE_CORE_POSTGRES_URL
(pointing to a fresh task-owned PostgreSQL database) on Linux to exercise two
live Core processes sharing the same PostgreSQL database, instance_id, and
Workspace with ``replica.enabled: true``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import asyncio
import os
import time
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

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
                'adapter_config': {
                    'inbound_secret': 'multi-replica-secret',
                    'signature_required': False,
                    'callback_timeout': 1,
                },
                'command_settings': {'enabled': True, 'prefixes': ['/'], 'processors': []},
                'event_bindings': [],
            },
        )
    )['uuid']


async def _poll_session_sync_lease(url: str, timeout: float = 10.0) -> bool:
    engine = create_async_engine(url)
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            async with engine.connect() as conn:
                row = (
                    await conn.execute(
                        sa.text("SELECT resource_kind FROM replica_leases WHERE resource_kind = 'session_sync' LIMIT 1")
                    )
                ).first()
            if row is not None:
                return True
            await asyncio.sleep(0.05)
        return False
    finally:
        await engine.dispose()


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

    # Sequential duplicate-key case: Core A accepts, Core B explicitly returns 409 duplicate
    resp_a = _send_sync(a, 'sess-idem', '/whoami multireplica', 'shared-idem-key-1')
    assert resp_a.status_code == 200, resp_a.text
    resp_b = _send_sync(b, 'sess-idem', '/whoami multireplica', 'shared-idem-key-1')
    assert resp_b.status_code == 409, resp_b.text
    assert resp_b.json()['code'] == 40901

    # Overlap case: hold one /sync request in flight, then a same-session request on the
    # peer replica must be rejected as busy; after release a retry must succeed.
    database_url = os.environ['LANGBOT_PERSISTENCE_CORE_POSTGRES_URL']
    with ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(_send_sync, a, 'sess-shared', 'hold-turn-in-flight', f'idem-{uuid.uuid4().hex}')
        assert asyncio.run(_poll_session_sync_lease(database_url)), 'first sync request did not acquire lease'
        busy = _send_sync(b, 'sess-shared', '/whoami multireplica', f'idem-{uuid.uuid4().hex}')
        assert busy.status_code == 409, busy.text
        assert busy.json()['code'] == 40901
        held_response = held.result(timeout=15)
        assert held_response.status_code == 200, held_response.text
        held_response.json()
    retry = _send_sync(b, 'sess-shared', '/whoami multireplica', f'idem-{uuid.uuid4().hex}')
    assert retry.status_code == 200, retry.text
    retry_body = retry.json()
    assert retry_body['code'] == 0 and retry_body['data']['message'], retry_body

    # Stop Core A -> graceful lease release allows Core B to continue serving the same session immediately
    _stop(a.process)
    assert b.process.is_running()
    resp_after_failover = _send_sync(b, 'sess-shared', '/whoami multireplica', f'idem-{uuid.uuid4().hex}')
    assert resp_after_failover.status_code == 200, resp_after_failover.text
    _start(a)
    assert _data(a.client.get('/api/v1/workspaces/current', headers=headers))['workspace']['uuid'] == ws_a['uuid']
