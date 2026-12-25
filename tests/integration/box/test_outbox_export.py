"""Real Docker file export through Core and the SDK, with ownership evidence."""

import base64
import json
import logging
import os
import shlex
import sys
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.box.binding import run_context
from langbot.pkg.box.runner import RunnerBoxService, binding_for, exported_message
from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain
from tests.utils.box import BOX_CONTEXT as _CONTEXT, docker_box, make_app, make_query
from tests.utils.artifact_store import seed_run, _artifact_store  # noqa: F401 -- fixture


@pytest.mark.asyncio
async def test_root_owned_output_exports_from_reused_box_without_cross_run_leaks(tmp_path, capfd, artifact_store):
    logger = logging.getLogger('test.box.outbox')
    if sys.platform == 'linux' and os.geteuid() == 0:
        pytest.skip('the Linux ownership regression requires non-root Core')
    app = make_app(logger)
    await artifact_store(app, _CONTEXT)
    async with docker_box(app, tmp_path / 'runtime-data') as box:
        api = RunnerBoxService(box)
        box._read_selected_files_network = AsyncMock(wraps=box._read_selected_files_network)
        first_box = await api.acquire(_CONTEXT, {'reuse_key': 'export-regression'})
        previous_file_id = None
        for index in range(2):
            acquired = await api.acquire(_CONTEXT, {'reuse_key': 'export-regression'})
            assert acquired['id'] == first_box['id']
            query = make_query(index)
            object.__setattr__(query, '_execution_context', _CONTEXT)
            run_context(query).binding = None
            await api.bind(_CONTEXT, query, f'export-run-{index}', acquired['id'])
            await seed_run(app, _CONTEXT, f'export-run-{index}')
            payload = f'exact input for run {index}'.encode()
            query.message_chain = MessageChain([File(name='input.txt', base64=base64.b64encode(payload).decode())])
            imported = await api.import_attachments(query, None)
            source = imported['items'][0]['path']
            outbox = f'/workspace/outbox/{binding_for(query).io_scope}'
            target = outbox + '/answer.txt'
            copied = await box.execute_tool(
                {'command': f'mkdir -p {shlex.quote(outbox)} && cp {shlex.quote(source)} {shlex.quote(target)}'},
                query,
            )
            assert copied['ok'], copied
            stat_script = (
                'import json, os, stat; '
                f's = os.stat({target!r}); '
                'print(json.dumps(dict(uid=s.st_uid, gid=s.st_gid, mode=stat.S_IMODE(s.st_mode))))'
            )
            evidence = await box.execute_tool({'command': 'python3 -c ' + shlex.quote(stat_script)}, query)
            assert evidence['ok'], evidence
            metadata = json.loads(evidence['stdout'])
            # Keep ownership evidence in CI logs even when the test passes.
            with capfd.disabled():
                print(f'Core uid={os.geteuid()}; Docker copy: {metadata}', flush=True)
            assert metadata['mode'] == 0o600
            if sys.platform == 'linux':
                # Linux CI exercises the issue's exact root-owned 0600 case.
                assert metadata['uid'] == 0
                assert metadata['gid'] == 0
            # Explicit selections always use the reader inside the bound Box.
            exported = await api.export_files(query, [target])
            assert len(exported['items']) == 1
            item = exported['items'][0]
            assert item['size'] == len(payload)
            assert item['name'] == 'answer.txt'
            message = await exported_message(app, query, [item['id']])
            assert base64.b64decode(message.root[0].base64) == payload
            if previous_file_id:
                from langbot_plugin.box.errors import BoxValidationError

                with pytest.raises(BoxValidationError, match='does not belong'):
                    await exported_message(app, query, [previous_file_id])
            previous_file_id = item['id']
            remaining = await box.execute_tool({'command': f'find {shlex.quote(outbox)} -type f'}, query)
            assert remaining['ok'], remaining
            assert remaining['stdout'].strip() == ''
            assert len(await api.sessions(_CONTEXT)) == 1
        assert box._read_selected_files_network.await_count == 2
