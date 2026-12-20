"""Idle assistant sandboxes lose their files after the configured retention."""

import asyncio
import contextlib
import datetime
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.box.errors import BoxValidationError
from langbot_plugin.box.models import BoxSpec

from langbot.pkg.box import assistant as assistant_module
from langbot.pkg.box.assistant import LAST_USED_KEY, AssistantSandbox

NOW = datetime.datetime(2026, 12, 2, 12, 0, tzinfo=datetime.UTC)


@pytest.fixture
def sandbox(monkeypatch):
    stored = {}

    @contextlib.asynccontextmanager
    async def tenant_uow(workspace):
        yield None

    async def get(uow, workspace, key):
        return stored.get((workspace, key))

    async def upsert(uow, workspace, key, value, target=None):
        stored[(workspace, key)] = value

    monkeypatch.setattr(assistant_module, 'get_workspace_metadata', get)
    monkeypatch.setattr(assistant_module, 'upsert_workspace_metadata', upsert)
    client = SimpleNamespace(delete_durable_workspace=AsyncMock())
    box = SimpleNamespace(
        managed_admission_required=False,
        client=client,
        _action_context=lambda execution: 'action',
        ap=SimpleNamespace(
            persistence_mgr=SimpleNamespace(tenant_uow=tenant_uow),
            instance_config=SimpleNamespace(data={'box': {}}),
            logger=logging.getLogger('sandbox-cleanup-test'),
        ),
    )
    item = AssistantSandbox(box)
    item.state = AsyncMock(return_value={'state': 'ready'})
    item.describe = AsyncMock(return_value={'state': 'ready', 'exists': True})
    spec = BoxSpec(session_id='assistant', backend='docker', durable_workspace='assistant')
    item._spec = AsyncMock(return_value=('execution', spec))
    return item, stored, client


CTX = SimpleNamespace(workspace_uuid='ws')


async def test_no_recorded_use_starts_the_period(sandbox):
    item, stored, client = sandbox
    assert await item.cleanup_idle(CTX, now=NOW) is False
    assert stored[('ws', LAST_USED_KEY)] == NOW.isoformat()
    client.delete_durable_workspace.assert_not_called()


async def test_an_empty_sandbox_records_nothing(sandbox):
    item, stored, client = sandbox
    item.describe.return_value = {'state': 'ready', 'exists': False}
    assert await item.cleanup_idle(CTX, now=NOW) is False
    assert ('ws', LAST_USED_KEY) not in stored


async def test_recent_use_keeps_the_files(sandbox):
    item, stored, client = sandbox
    stored[('ws', LAST_USED_KEY)] = (NOW - datetime.timedelta(days=29)).isoformat()
    assert await item.cleanup_idle(CTX, now=NOW) is False
    client.delete_durable_workspace.assert_not_called()


async def test_idle_past_retention_deletes_the_files_once(sandbox):
    item, stored, client = sandbox
    stored[('ws', LAST_USED_KEY)] = (NOW - datetime.timedelta(days=31)).isoformat()
    assert await item.cleanup_idle(CTX, now=NOW) is True
    client.delete_durable_workspace.assert_awaited_once_with(item._spec.return_value[1], action_context='action')
    assert stored[('ws', LAST_USED_KEY)] == ''
    # Nothing recorded and nothing kept: the next sweep does not delete again.
    item.describe.return_value = {'state': 'ready', 'exists': False}
    assert await item.cleanup_idle(CTX, now=NOW) is False
    client.delete_durable_workspace.assert_awaited_once()


async def test_cleanup_rechecks_storage_binding_before_deleting(sandbox):
    item, stored, client = sandbox
    old = (NOW - datetime.timedelta(days=31)).isoformat()
    stored['ws', LAST_USED_KEY] = old
    item._spec.return_value = ('execution', SimpleNamespace(backend='opensandbox'))
    with pytest.raises(BoxValidationError, match='volume configuration mismatch'):
        await item.cleanup_idle(CTX, now=NOW)
    client.delete_durable_workspace.assert_not_awaited()
    assert stored['ws', LAST_USED_KEY] == old


async def test_zero_keeps_everything_and_custom_days_apply(sandbox):
    item, stored, client = sandbox
    stored[('ws', LAST_USED_KEY)] = (NOW - datetime.timedelta(days=400)).isoformat()
    item.ap.instance_config.data = {'box': {'assistant_sandbox_retention_days': 0}}
    assert await item.cleanup_idle(CTX, now=NOW) is False
    item.ap.instance_config.data = {'box': {'assistant_sandbox_retention_days': 7}}
    stored[('ws', LAST_USED_KEY)] = (NOW - datetime.timedelta(days=8)).isoformat()
    assert await item.cleanup_idle(CTX, now=NOW) is True


async def test_unavailable_sandboxes_are_left_alone(sandbox):
    item, stored, client = sandbox
    stored[('ws', LAST_USED_KEY)] = (NOW - datetime.timedelta(days=90)).isoformat()
    item.state.return_value = {'state': 'backend_unavailable'}
    assert await item.cleanup_idle(CTX, now=NOW) is False
    client.delete_durable_workspace.assert_not_called()


async def test_uses_are_recorded_at_most_hourly(sandbox, monkeypatch):
    item, stored, client = sandbox
    await item.touch('ws')
    first = stored[('ws', LAST_USED_KEY)]
    await item.touch('ws')
    assert stored[('ws', LAST_USED_KEY)] == first
    stored[('ws', LAST_USED_KEY)] = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2)).isoformat()
    await item.touch('ws')
    assert stored[('ws', LAST_USED_KEY)] != first


async def test_cleanup_sees_use_by_current_lock_holder(sandbox):
    item, stored, client = sandbox
    stored[('ws', LAST_USED_KEY)] = (NOW - datetime.timedelta(days=31)).isoformat()
    async with item._lock(CTX):
        cleanup = asyncio.create_task(item.cleanup_idle(CTX, now=NOW))
        await asyncio.sleep(0)
        stored[('ws', LAST_USED_KEY)] = NOW.isoformat()
    assert not await cleanup
    client.delete_durable_workspace.assert_not_called()


async def test_opensandbox_retention_retries_if_a_turn_reopened(sandbox):
    item, stored, client = sandbox
    item.ap.instance_config.data['box'] = {
        'backend': 'opensandbox',
        'local': {'profile': 'network_extended'},
        'workspace_storage': {'provider': 'opensandbox'},
    }
    spec = SimpleNamespace(backend='opensandbox')
    item._spec.return_value = ('execution', spec)
    old = (NOW - datetime.timedelta(days=40)).isoformat()
    stored['ws', LAST_USED_KEY] = old
    client.delete_durable_workspace.side_effect = [False, True]
    assert not await item.cleanup_idle(CTX, now=NOW)
    client.delete_durable_workspace.assert_awaited_once_with(spec, action_context='action', only_if_asleep=True)
    assert stored['ws', LAST_USED_KEY] == old
    assert await item.cleanup_idle(CTX, now=NOW)
    assert not await item.last_used('ws')


@pytest.mark.parametrize('value, expected', [('12', 12), (-2, 0), (None, 30), ('invalid', 30)])
def test_retention_is_independent_of_workspace_validation(sandbox, value, expected):
    item, _, _ = sandbox
    item.ap.instance_config.data['box'] = {
        'assistant_sandbox_retention_days': value,
        'workspace_storage': {'provider': 'unknown'},
    }
    assert item.retention_days() == expected
