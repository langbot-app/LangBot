import asyncio
import datetime
import importlib
import runpy
from pathlib import Path

from langbot.pkg.entity.persistence.monitoring import MonitoringMessage
from langbot.pkg.plugin import tombstone


async def scan_idle_fixture(ap):
    binding = await ap.workspace_service.get_local_execution_binding()
    execution = ap.plugin_connector._execution_from_binding(binding)
    while not Path('age-fixture').exists():
        await asyncio.sleep(0.2)
    migration = importlib.import_module('langbot.pkg.persistence.alembic.versions.0070_backfill_plugin_inbound')
    assert await tombstone.sweep_one(ap, execution, dry_run=True) == 0
    days = int(Path('age-fixture').read_text())
    old = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(days=days)
    async with ap.persistence_mgr.tenant_uow(binding.workspace_uuid) as uow:
        uow.session.add(
            MonitoringMessage(
                id='fixture',
                workspace_uuid=binding.workspace_uuid,
                timestamp=old,
                bot_id='test',
                bot_name='test',
                pipeline_id='test',
                pipeline_name='test',
                message_content='fixture',
                session_id='test',
                status='success',
                level='info',
            )
        )
    async with ap.persistence_mgr.get_db_engine().begin() as connection:
        await connection.run_sync(migration.backfill)
    assert await tombstone.sweep_one(ap, execution, dry_run=True) == int(days >= 3)
    count = await tombstone.sweep_one(ap, execution, dry_run=False)
    Path('scan-count').write_text(str(count))


tombstone.sweep_loop = scan_idle_fixture
runpy.run_module('langbot', run_name='__main__')
