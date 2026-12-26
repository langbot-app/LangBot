"""Real Docker upgrade verification for network-only private Box workspaces.

Covers upgrading an existing deployment whose config still contains removed
legacy Box keys and whose data directory contains pre-existing ``tenants/``
files:
1. Core and BoxRuntime start cleanly with deprecation/legacy warnings.
2. Pre-existing ``tenants/`` files remain untouched on disk (non-destructive).
3. New runs execute end-to-end in Runtime-owned private workspaces, including
   attachment upload, timeout recovery in the same run, and explicit export.
4. Legacy MCP ``box.host_path`` fails explicitly without affecting normal specs.
"""

from __future__ import annotations

import base64
import logging
import shlex

import pytest

from langbot.pkg.agent.runner.output_files import exported_message
from langbot.pkg.box.binding import binding_for
from langbot.pkg.box.runner import RunnerBoxService
from langbot.pkg.box.service import BoxService
from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain
from langbot_plugin.box.errors import BoxValidationError
from langbot_plugin.box.runtime import BoxRuntime
from tests.utils.box import (
    FixtureDockerBackend,
    InProcessBoxRuntimeClient,
    BOX_CONTEXT as _CONTEXT,
    make_app,
    make_query,
)
from tests.utils.artifact_store import _artifact_store, seed_run  # noqa: F401 -- fixture


@pytest.mark.asyncio
async def test_upgrade_legacy_config_and_workspace_is_non_destructive_with_timeout_recovery(
    tmp_path,
    artifact_store,
    caplog,
):
    logger = logging.getLogger('test.box.upgrade')
    backend = FixtureDockerBackend(logger)
    if not await backend.is_available():
        pytest.skip('Docker is required for upgrade integration verification')

    legacy_tenants_file = tmp_path / 'data' / 'box' / 'default' / 'tenants' / 'ws-legacy' / 'important.txt'
    legacy_tenants_file.parent.mkdir(parents=True, exist_ok=True)
    legacy_payload = b'pre-upgrade user artifact must never be deleted'
    legacy_tenants_file.write_bytes(legacy_payload)

    app = make_app(logger)
    await artifact_store(app, _CONTEXT)
    legacy_box_config = {
        'enabled': True,
        'backend': 'docker',
        'file_transfer_mode': 'legacy',
        'workspace_mode': 'shared',
        'local': {
            'host_root': str(tmp_path / 'data' / 'box'),
            'default_workspace': str(tmp_path / 'data' / 'box' / 'default'),
            'allowed_mount_roots': [str(tmp_path / 'data' / 'box')],
            'skills_root': str(tmp_path / 'data' / 'skills'),
            'image': 'python:3.12-alpine',
        },
        'local_mounts': [{'name': 'docs', 'host_path': str(tmp_path)}],
    }
    app.instance_config.data['box'] = legacy_box_config

    runtime = BoxRuntime(
        logger=logger,
        backends=[backend],
        max_sessions=2,
        data_dir=tmp_path / 'data' / 'box',
    )
    box = BoxService(app, client=InProcessBoxRuntimeClient(logger, runtime, namespace_sessions=True))
    runner = RunnerBoxService(box)

    with caplog.at_level(logging.WARNING):
        runtime.init(legacy_box_config)
        await box.initialize()

    try:
        # 1. Deprecated config keys and legacy tenants/ directory emit warnings without blocking startup.
        warning_text = '\n'.join(record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING)
        assert 'file_transfer_mode' in warning_text
        assert 'workspace_mode' in warning_text
        assert 'local_mounts' in warning_text
        assert 'tenants' in warning_text

        # 2. Legacy host_path mount on MCP/Box spec fails explicitly with actionable guidance.
        with pytest.raises(BoxValidationError, match='Host filesystem mounts are not supported'):
            box.build_spec({'session_id': 'legacy-mcp', 'host_path': str(tmp_path)})

        # Normal spec still succeeds cleanly.
        normal_spec = box.build_spec({'session_id': 'normal-mcp'})
        assert normal_spec.host_path is None

        # 3. Real Docker run: acquire -> bind -> upload -> exec -> timeout -> same-run recovery -> export.
        acquired = await runner.acquire(_CONTEXT, {'reuse_key': 'upgrade-smoke'})
        query = make_query(1, bound=False)
        object.__setattr__(query, '_execution_context', _CONTEXT)
        await runner.bind(_CONTEXT, query, 'upgrade-run-1', acquired['id'])
        await seed_run(app, _CONTEXT, 'upgrade-run-1')

        first_gen = binding_for(query).session_generation
        assert first_gen

        # Timeout tears down the container (killing any background leak), and the next exec recovers cleanly.
        timed_out = await box.execute_tool(
            {
                'command': 'rm -f /tmp/upgrade-timeout-leak; sleep 3; printf LEAK > /tmp/upgrade-timeout-leak',
                'timeout_sec': 1,
            },
            query,
        )
        assert timed_out['status'] == 'timed_out'

        recovered = await box.execute_tool(
            {'command': 'test ! -e /tmp/upgrade-timeout-leak && printf UPGRADE_TIMEOUT_RECOVERY_OK'},
            query,
        )
        assert recovered['ok'] is True, recovered
        assert 'UPGRADE_TIMEOUT_RECOVERY_OK' in recovered['stdout']
        assert binding_for(query).session_generation != first_gen

        # Upload -> transform -> explicit export works on the recovered private workspace.
        input_bytes = b'upgraded-network-only-payload'
        query.message_chain = MessageChain([File(name='note.txt', base64=base64.b64encode(input_bytes).decode())])
        imported = await runner.import_attachments(query, None)
        source_path = imported['items'][0]['path']
        outbox = f'/workspace/outbox/{binding_for(query).io_scope}'
        target_path = f'{outbox}/result.txt'

        copied = await box.execute_tool(
            {'command': f'mkdir -p {shlex.quote(outbox)} && cp {shlex.quote(source_path)} {shlex.quote(target_path)}'},
            query,
        )
        assert copied['ok'] is True, copied

        exported = await runner.export_files(query, [target_path])
        assert len(exported['items']) == 1
        message = await exported_message(app, query, [exported['items'][0]['id']])
        assert base64.b64decode(message[0].base64) == input_bytes
    finally:
        await box.shutdown()

    # 4. Pre-existing legacy tenants/ files remain completely untouched on disk.
    assert legacy_tenants_file.read_bytes() == legacy_payload
