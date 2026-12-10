"""Exercise the registered Host action against a real run lease and Artifact store."""
# ruff: noqa: F811

import asyncio
import base64
import datetime as dt
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources
from langbot_plugin.box.errors import BoxValidationError
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action

from langbot.pkg.agent.runner import output_files
from langbot.pkg.agent.runner.session_registry import AgentRunSessionRegistry
from langbot.pkg.box.runner import exported_message
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.plugin import agent_run_support, box_actions
from tests.integration.storage.test_artifact_run_outputs import _end_run, _output_rows, _start_run
from tests.integration.storage.test_artifacts import artifact_replicas, persistence_case, replicas  # noqa: F401


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def invoke_output(artifact_replicas, monkeypatch):
    case = artifact_replicas
    registry = AgentRunSessionRegistry()
    monkeypatch.setattr(agent_run_support, 'get_session_registry', lambda: registry)
    actions = {}

    class Handler:
        ap = case.a.app

        async def _require_plugin_action_context(self):
            return case.a.context, None

        @staticmethod
        def _execution_context(context):
            return context

        @staticmethod
        def action(name):
            def add(function):
                actions[name] = function
                return function

            return add

    box_actions.register(Handler())

    async def start(*, granted=True):
        context = await _start_run(case)
        run_id = context.trigger_principal.run_id
        query = SimpleNamespace(_execution_context=case.a.context)
        await registry.register(
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=None,
            plugin_identity='test/runner',
            resources=AgentResources().model_dump(mode='json'),
            available_apis={'run_outputs': granted, 'box': False},
            execution_query=query,
            workspace_id=case.context.workspace_uuid,
        )

        async def invoke(action=Action.REGISTER_RUN_OUTPUT, **overrides):
            data = {'caller_plugin_identity': 'test/runner', 'run_id': run_id}
            if action == Action.REGISTER_RUN_OUTPUT:
                data.update(filename='output.txt', mime_type='text/plain', content_base64='YWJj', upload_id='one')
            return await actions[action]({**data, **overrides})

        return SimpleNamespace(query=query, invoke=invoke, context=context)

    return case, start


async def test_run_output_upload_retries_grants_and_expiry(invoke_output):
    case, start = invoke_output
    a, b, denied = await start(), await start(), await start(granted=False)
    assert (await denied.invoke()).code != 0
    assert (await a.invoke(caller_plugin_identity='other/plugin')).code != 0
    assert (await a.invoke(filename='../escape.txt')).code != 0
    assert (await a.invoke(upload_id='')).code != 0
    assert (await a.invoke(content_base64='bad?')).code != 0
    first, retry = await asyncio.gather(a.invoke(), a.invoke())
    assert first.code == 0 and first.data == retry.data
    file = first.data['file']
    assert file['source'] == 'tool_output' and file['lifecycle'] == 'temporary'
    assert file['id'] != file['artifact_id'] and 'path' not in file
    assert len(await _output_rows(case, a.context)) == 1
    for changes in ({'content_base64': 'YQ=='}, {'mime_type': 'text/csv'}, {'filename': 'different.txt'}):
        assert (await a.invoke(**changes)).code != 0
    other = (await b.invoke()).data['file']
    assert other['id'] != file['id']
    assert (await b.invoke(Action.READ_RUN_FILE, file_id=file['id'])).code != 0
    assert (await a.invoke(Action.READ_RUN_FILE, file_id=file['artifact_id'])).code != 0
    read = await a.invoke(Action.READ_RUN_FILE, file_id=file['id'])
    assert read.code == 0 and 'abc' in str(read.data['contents'])
    assert (await a.invoke(Action.COMMIT_RUN_FILES, file_ids=[file['id']])).code != 0
    chain = await exported_message(case.a.app, a.query, [file['id']], consume=True)
    assert chain[0].name == 'output.txt' and base64.b64decode(chain[0].base64) == b'abc'
    with pytest.raises(BoxValidationError, match='already been submitted'):
        await exported_message(case.a.app, a.query, [file['id']])
    async with case.a.app.persistence_mgr.tenant_uow(a.context.workspace_uuid) as uow:
        await uow.execute(
            sa.update(AgentRun)
            .where(
                AgentRun.run_id == a.context.trigger_principal.run_id, AgentRun.workspace_id == a.context.workspace_uuid
            )
            .values(cancel_requested_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))
        )
    assert (await a.invoke()).code != 0
    assert (await a.invoke(upload_id='cancelled')).code != 0
    await _end_run(case, a.context)
    assert (await a.invoke()).code != 0
    assert (await a.invoke(upload_id='two')).code != 0


async def test_upload_limits_and_run_finalization(invoke_output, monkeypatch):
    case, start = invoke_output
    run = await start()
    monkeypatch.setattr(output_files, 'MAX_ARTIFACT_BYTES', 2)
    assert (await run.invoke()).code != 0
    monkeypatch.setattr(output_files, 'MAX_ARTIFACT_BYTES', 3)
    monkeypatch.setattr(output_files, 'MAX_RUN_OUTPUT_BYTES', 5)
    first = await run.invoke()
    assert first.code == 0
    assert (await run.invoke(upload_id='two')).code != 0
    monkeypatch.setattr(output_files, 'MAX_RUN_OUTPUT_FILES', 1)
    assert (await run.invoke(upload_id='two', content_base64='')).code != 0
    assert (await run.invoke()).data == first.data

    late = await start()
    written, resume = asyncio.Event(), asyncio.Event()
    publish = case.a.app.artifact_service.create_run_output

    async def delayed(*args):
        result = await publish(*args)
        written.set()
        await resume.wait()
        return result

    monkeypatch.setattr(case.a.app.artifact_service, 'create_run_output', delayed)
    incoming = asyncio.create_task(late.invoke())
    await asyncio.wait_for(written.wait(), 5)
    late.query._run_files_closing = True
    resume.set()
    assert (await incoming).code != 0
    assert not late.query._run_outputs.exported
    assert (await late.invoke()).code != 0


async def test_cancelled_upload_response_can_retry_without_duplicate_asset(invoke_output, monkeypatch):
    case, start = invoke_output
    run = await start()
    stored, resume = asyncio.Event(), asyncio.Event()
    create = case.a.app.artifact_service.create_run_output

    async def delayed(*args):
        metadata = await create(*args)
        stored.set()
        await resume.wait()
        return metadata

    monkeypatch.setattr(case.a.app.artifact_service, 'create_run_output', delayed)
    upload = asyncio.create_task(run.invoke())
    await asyncio.wait_for(stored.wait(), timeout=5)
    upload.cancel()
    retry = asyncio.create_task(run.invoke())
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await upload
    recovered = await asyncio.wait_for(retry, timeout=5)
    assert recovered.code == 0
    rows = await _output_rows(case, run.context)
    assert [row['id'] for row in rows] == [recovered.data['file']['artifact_id']]
