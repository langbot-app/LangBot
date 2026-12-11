import asyncio
import datetime
import runpy
from pathlib import Path

from langbot.pkg.persistence.plugin_idle import touch
from langbot.pkg.plugin import tombstone


async def scan_idle_fixture(ap):
    binding = await ap.workspace_service.get_local_execution_binding()
    execution = ap.plugin_connector._execution_from_binding(binding)
    while not Path('age-fixture').exists():
        await asyncio.sleep(0.2)
    old = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(days=4)
    async with ap.persistence_mgr.tenant_uow(binding.workspace_uuid) as uow:
        await touch(uow, binding.workspace_uuid, old)
    count = await tombstone.sweep_one(ap, execution, dry_run=False)
    Path('scan-count').write_text(str(count))


tombstone.sweep_loop = scan_idle_fixture
runpy.run_module('langbot', run_name='__main__')
