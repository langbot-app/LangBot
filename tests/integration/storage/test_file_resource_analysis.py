"""Storage diagnostics read scoped metadata once without multiplying bytes by holds."""

import pytest

from langbot.pkg.api.http.controller.groups.system import SystemRouterGroup
from langbot.pkg.api.http.service.maintenance import MaintenanceService
from tests.integration.skill.test_persistent_skill_replicas import _data
from tests.integration.storage.test_artifact_input_costs import _statements
from tests.integration.storage.test_artifact_run_outputs import _start_run
from tests.integration.storage.artifact_helpers import (
    artifact_replicas,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_file_resources_do_not_fetch_contents_or_count_held_bytes_twice(artifact_replicas):  # noqa: F811
    case = artifact_replicas
    service = case.a.app.artifact_service
    artifact = await service.create(case.context, 'private.txt', b'payload')
    await service.retain(case.context, artifact['id'])
    run = await _start_run(case)
    await service.bind_run_inputs(case.context, run, [artifact['id']])

    case.a.app.task_mgr = None
    case.a.app.maintenance_service = MaintenanceService(case.a.app)
    await SystemRouterGroup(case.a.app, case.a.client.app).initialize()
    url = '/api/v1/system/storage-analysis'
    assert (await case.a.client.get(url)).status_code == 401
    with _statements(case) as sql:
        result = await _data(await case.a.client.get(url, headers=case.headers))
    stats = result['file_resources']
    assert stats['artifacts']['no_expiry'] == {'count': 1, 'size_bytes': 7}
    assert stats['references'] == {'principal': {'count': 1}, 'run_input': {'count': 1}}
    assert stats['content_objects']['artifact'] == {'count': 1, 'size_bytes': 7}
    assert artifact['id'] not in str(stats)
    assert len([q for q in sql if ' from content_objects ' in q]) == 1
    assert not any('content_objects.value' in q for q in sql)
    await service.release_run_inputs(run)
    result = await _data(await case.a.client.get(url, headers=case.headers))
    assert result['file_resources']['references'] == {'principal': {'count': 1}}
