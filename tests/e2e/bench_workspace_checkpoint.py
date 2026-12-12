"""Fixed-size Docker checkpoint benchmark. Invoke this file explicitly with pytest.

The measured operation starts after the source sandbox has gone idle. RESULTS is an
optional JSONL destination. Each invocation runs three independent 64 MiB fixtures.
Copy this file outside the checkout to run the same instrumentation against an older SHA.
"""

import json
import os
from pathlib import Path
import time
from types import SimpleNamespace

import pytest
from langbot_plugin.box import workspace_checkpoint as codec
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.entities.io.context import ActionContext
from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV

from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.box.checkpoints import WorkspaceCheckpoints
from tests.unit_tests.box.test_workspace_checkpoints import endpoint
from tests.utils.artifact_store import _artifact_store  # noqa: F401 -- real tenant database fixture


@pytest.mark.parametrize('sample', [1, 2, 3])
@pytest.mark.asyncio
async def test_checkpoint_cost(tmp_path, artifact_store, monkeypatch, sample):
    monkeypatch.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(tmp_path / 'packets'))
    context = ExecutionContext(
        instance_uuid='checkpoint-cost', workspace_uuid='00000000-0000-0000-0000-000000000001', placement_generation=1
    )
    action = ActionContext(
        instance_uuid=context.instance_uuid,
        workspace_uuid=context.workspace_uuid,
        placement_generation=context.placement_generation,
    )
    ap = await artifact_store(SimpleNamespace(instance_config=SimpleNamespace(data={})), context)
    store = WorkspaceCheckpoints(ap)
    spec = BoxSpec(
        session_id='assistant',
        durable_workspace='assistant',
        backend='docker',
        image='python:3.12-alpine',
        cmd='true',
        cpus=0.5,
        memory_mb=192,
        pids_limit=32,
        timeout_sec=60,
        workspace_quota_mb=96,
    )
    counters = {}
    walk = codec.os.walk
    read = codec.read_workspace_file

    def counted_walk(root, *args, **kwargs):
        if Path(root).parent.name == '.langbot-durable-workspaces':
            counters['walk'] += 1
        return walk(root, *args, **kwargs)

    def counted_read(root, path, limit):
        data = read(root, path, limit)
        counters['hashed_bytes'] += len(data)
        return data

    monkeypatch.setattr(codec.os, 'walk', counted_walk)
    monkeypatch.setattr(codec, 'read_workspace_file', counted_read)

    async def record(label, operation):
        counters.update(walk=0, hashed_bytes=0)
        started = time.perf_counter()
        result = await operation
        row = {'sample': sample, 'case': label, 'seconds': time.perf_counter() - started, **counters, **result}
        line = json.dumps(row)
        print(line, flush=True)
        if destination := os.environ.get('RESULTS'):
            with open(destination, 'a', encoding='utf-8') as output:
                output.write(line + '\n')

    async with endpoint(tmp_path / 'a', context) as first, endpoint(tmp_path / 'b', context) as second:

        async def source(request, **params):
            return await first.workspace_checkpoint(request, action, **params)

        async def target(request, **params):
            return await second.workspace_checkpoint(request, action, **params)

        async def command(client, script):
            result = await client.execute(spec.model_copy(update={'cmd': script}), action)
            assert result.ok, result.stderr
            await client.delete_session(spec.session_id, action_context=action)
            return result.stdout

        try:
            await command(
                first,
                'cd /workspace && python -c "from pathlib import Path; [Path(str(i)).write_bytes(bytes([i])*8388608) for i in range(8)]"',
            )
            await record('initial_save', store.save(context, spec, source))
            await record('cold_restore', store.restore(context, spec, target))
            await record('equal_restore', store.restore(context, spec, target))
            output = await command(
                second,
                "cd /workspace && python -c \"from pathlib import Path; assert all(Path(str(i)).read_bytes()==bytes([i])*8388608 for i in range(8)); Path('0').write_bytes(b'x'*8388608); print('verified')\"",
            )
            assert output.strip() == 'verified'
            await record('incremental_save', store.save(context, spec, target))
        finally:
            await first.delete_durable_workspace(spec, action)
            await second.delete_durable_workspace(spec, action)
