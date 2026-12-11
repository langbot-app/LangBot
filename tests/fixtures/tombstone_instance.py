import asyncio
import datetime
import importlib
import runpy
from pathlib import Path

from langbot.pkg.entity.persistence.workspace import WorkspaceMessageUsageDaily
from langbot.pkg.plugin import tombstone


async def scan_idle_fixture(ap):
    binding = await ap.workspace_service.get_local_execution_binding()
    execution = ap.plugin_connector._execution_from_binding(binding)
    while not Path('age-fixture').exists():
        await asyncio.sleep(0.2)
    migration = importlib.import_module('langbot.pkg.persistence.alembic.versions.0070_backfill_plugin_inbound')
    assert await tombstone.sweep_one(ap, execution, dry_run=True) == 0
    old = datetime.datetime.now(datetime.UTC).date() - datetime.timedelta(days=4)
    async with ap.persistence_mgr.tenant_uow(binding.workspace_uuid) as uow:
        uow.session.add(
            WorkspaceMessageUsageDaily(workspace_uuid=binding.workspace_uuid, usage_date=old, message_count=1)
        )
    async with ap.persistence_mgr.get_db_engine().begin() as connection:
        await connection.run_sync(migration.backfill)
    assert await tombstone.sweep_one(ap, execution, dry_run=True) == 1
    count = await tombstone.sweep_one(ap, execution, dry_run=False)
    Path('scan-count').write_text(str(count))


tombstone.sweep_loop = scan_idle_fixture
runpy.run_module('langbot', run_name='__main__')
