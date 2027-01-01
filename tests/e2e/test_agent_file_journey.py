"""Follow one real attachment through a live LocalAgent, durable EBA, lbctl and a loopback IM peer."""

import asyncio
import base64
import shlex
import time
from contextlib import AsyncExitStack
import hashlib
import io
import json
import os
from xml.etree import ElementTree as ET
import zipfile

import httpx
import pytest

from tests.e2e.test_codex_video_delivery import _create_runner_bot, _data, _webhook_payload, feishu  # noqa: F401
from tests.e2e.test_runtime_file_delivery import connected_node
from tests.e2e.utils import codex_order_app_server as xlsx
from tests.e2e.utils.journey_storage import journey_storage  # noqa: F401
from tests.e2e.utils.local_agent import (
    E2E_KB_UUID,
    FAKE_MODEL_UUID,
    LOCAL_RUNNER_ID,
    FakeToolManager,
    FakeKnowledgeBase,
    inject_llm_model,
    inject_knowledge_base,
    local_agent_workspace,
    make_binding,
    make_event,
    message_text,
    scripted_tool_call,
)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not os.environ.get('LANGBOT_TEST_LBCTL'), reason='requires paired lbctl'),
]


def _orders():
    # Columns A and B encode amount and paid flag. The cancelled row must not contribute.
    source = io.BytesIO(xlsx.order_book([100, 200, 50]))
    stream = io.BytesIO()
    with zipfile.ZipFile(source) as archive, zipfile.ZipFile(stream, 'w') as output:
        for name in archive.namelist():
            raw = archive.read(name)
            if name.endswith('sheet1.xml'):
                sheet = ET.fromstring(raw)
                for i, row in enumerate(sheet.iter(f'{{{xlsx.SHEET}}}row'), 1):
                    flag = ET.SubElement(row, f'{{{xlsx.SHEET}}}c', r=f'B{i}')
                    ET.SubElement(flag, f'{{{xlsx.SHEET}}}v').text = str(int(i < 3))
                raw = ET.tostring(sheet)
            output.writestr(name, raw)
    return stream.getvalue()


def _setup(client, headers, runner, peer):
    child = _data(
        client.post(
            '/api/v1/agents',
            headers=headers,
            json={
                'kind': 'agent',
                'name': 'Settlement',
                'config': {
                    'runner': {'id': runner},
                    'runner_config': {runner: {'timeout': 45}},
                    'allowed_platform_tools': [],
                    'allowed_tools': [],
                },
            },
        )
    )['uuid']
    bot, parent = _create_runner_bot(
        client,
        headers,
        {
            'model': {'primary': FAKE_MODEL_UUID, 'fallbacks': []},
            'knowledge-bases': [E2E_KB_UUID],
            'knowledge-tool-enabled': True,
            'knowledge-auto-retrieve': False,
            'box-enabled': False,
            'timeout': 90,
            'date-grounding': False,
        },
        peer,
        'lark-omni',
        'agent',
        'Settlement manager',
        runner_id=LOCAL_RUNNER_ID,
        agent_config={'allowed_platform_tools': ['event_reply'], 'allowed_tools': []},
        return_processor=True,
    )
    grants = [
        _data(
            client.put(
                f'/api/v1/artifacts/producers/agent/{agent}/publication', headers=headers, json={'enabled': True}
            )
        )
        for agent in (parent, child)
    ]
    assert grants[0]['manager_id'] == grants[1]['manager_id'] and grants[0]['manager_type'] == 'account'
    return bot, parent, child, grants[0]['manager_id']


async def _host_step(ap, parent, child, manager, task, observed):
    """The test supplies the business decision. No model tool or saved Agent policy dispatches a job."""
    from langbot.pkg.agent.runner.run_ledger_store import HandoffConflict
    from langbot.pkg.agent.runner.session_registry import get_session_registry
    from langbot.pkg.agent.runner.run_context import run_context

    active = await get_session_registry().list_active_runs()
    [session] = [s for s in active if s['authorization']['processor_id'] == parent]
    query = session['execution_query']
    state = run_context(query)
    assert state.box is None  # The originating Agent runs with Box disabled.
    caller = await ap.artifact_service.resolve_owner(state.execution_context, 'account', manager)
    handoffs = ap.agent_run_orchestrator.handoffs
    step = handoffs.from_run(caller, query, 'verify-order-workbook')
    refs = [ref for ref, item in state.inputs.entries.items() if item.component.name == '订单.xlsx']
    assert len(refs) == 1

    async def submit():
        async with ap.persistence_mgr.tenant_scope(caller.workspace_uuid):
            return await step.publish_and_submit(child, task, refs, ttl_seconds=55)

    accepted, replay = await asyncio.gather(submit(), submit())
    assert accepted['run_id'] == replay['run_id']
    with pytest.raises(HandoffConflict):
        await step.publish_and_submit(child, task + ' changed', refs, ttl_seconds=55)
    observed.update(parent=step.parent, child=accepted['run_id'], request_id=step.request_id)
    receipt = await handoffs.wait_for_receipt(caller, step.request_id, time.time() + 55)
    assert receipt['run_id'] == accepted['run_id'] and receipt['status'] == 'completed', receipt
    (published,) = receipt['output_artifact_ids']
    with pytest.raises(PermissionError):
        await step.collect(['draft'])
    assert state.box is None  # Publishing an input and reading a receipt need no sandbox.
    return step, published


async def _verify_in_box(ap, box, fake, caller, artifact_id, observed):
    """Use a fresh Run. The only source is the child's authorized published artifact."""
    from langbot.pkg.agent.runner.run_inputs import InputGrant
    from langbot.pkg.agent.runner.run_context import run_context
    from langbot.pkg.box.binding import binding_for

    event = make_event(event_id='verify', conversation_id='verify', text='Verify the settlement and export a copy.')
    grant = await InputGrant.prepare(ap.artifact_service, caller, [artifact_id], event.input)
    binding = make_binding(
        allowed_tool_names=['exec'], runner_config={'box-enabled': True, 'box-session-id-template': '{run_id}'}
    )
    binding.processor_type = 'pipeline'
    scope = await ap.plugin_connector._current_execution_context()

    class Verifier(FakeToolManager):
        async def get_resolved_tool_catalog(self, *args, **kwargs):
            return [{'name': 'exec', 'source': 'native', 'source_id': None}]

        async def get_tool_schema(self, *args, **kwargs):
            return 'Verify a settlement workbook.', {'type': 'object', 'properties': {'query': {'type': 'string'}}}

        async def execute_func_call(self, name, parameters, query=None, source_ref=None):
            assert name == 'exec'
            active = binding_for(query)
            observed['verifier'] = active.run_id
            source = run_context(query).ensure_box().file_plan.inputs[artifact_id]
            self.out = f'/workspace/outbox/{active.io_scope}/commission.xlsx'
            script = (
                'import sys,zipfile,shutil,xml.etree.ElementTree as ET;'
                "z=zipfile.ZipFile(sys.argv[1]);s=ET.fromstring(z.read('xl/worksheets/sheet1.xml'));"
                "assert [int(v.text) for v in s.findall('.//{*}v')]==[2,300,15];"
                'shutil.copyfile(sys.argv[1],sys.argv[2])'
            )
            result = await box.execute_tool({'command': shlex.join(['python', '-c', script, source, self.out])}, query)
            assert result['ok'] and set(active.imported) == {artifact_id}, result
            self.checked = True
            return result

    manager = Verifier()

    def export(**kwargs):
        assert manager.checked
        call = scripted_tool_call('export_box_files', call_id='export')
        call.tool_calls[0].function.arguments = json.dumps({'paths': [manager.out]})
        return call

    fake.queue_llm_responses(scripted_tool_call('exec'), export, 'Verified')
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ap, 'tool_mgr', manager)
        messages = [
            m
            async for m in ap.agent_run_orchestrator.run(
                event, binding, adapter_context={'_execution_context': scope, '_input_grant': grant}
            )
        ]
    [attachment] = [a for m in messages for a in (m.attachments or [])]
    return base64.b64decode(attachment.base64)


@pytest.mark.parametrize('verify_box', [False, True], ids=['direct', 'docker'])
def test_order_workbook_round_trip(
    unused_tcp_port_factory,
    feishu,  # noqa: F811
    verify_box,
    record_testsuite_property,
    journey_storage,  # noqa: F811
):
    raw = _orders()
    case = 'docker' if verify_box else 'direct'
    message_id, group = 'om_commission_' + case, 'oc_commission_' + case
    replies_before = len(feishu.file_replies)
    key = 'file_v3_orders'
    resource = f'/open-apis/im/v1/messages/{message_id}/resources/{key}?type=file'
    feishu.workbooks[resource] = raw
    instruction = '请按知识库佣金规则生成结算表'
    payload = _webhook_payload(
        message_id,
        group,
        'group',
        'post',
        {
            'content': [
                [{'tag': 'text', 'text': instruction}, {'tag': 'file', 'file_key': key, 'file_name': '订单.xlsx'}]
            ]
        },
    )
    observed = {}
    errors = []
    done = asyncio.Event()

    async def probe(ap):
        fake = await inject_llm_model(ap)
        kb = inject_knowledge_base(ap, 'commission-v3 paid=5%')
        decoy = FakeKnowledgeBase(['commission-v0 paid=90%'])
        decoy.get_uuid = lambda: 'excluded-kb'
        ap.rag_mgr.knowledge_bases[decoy.get_uuid()] = decoy

        async def lookup(context, kb_uuid):
            return ap.rag_mgr.knowledge_bases.get(kb_uuid)

        ap.rag_mgr.get_knowledge_base_by_uuid = lookup
        # The model fixture only looks up the rule and replies. The test harness
        # coordinates the private Run outside the Runner with its own authorization.
        rule = asyncio.get_running_loop().create_future()
        verified_files = asyncio.get_running_loop().create_future()

        async def respond(*, messages, funcs, **kwargs):
            try:
                tools = {f.name for f in funcs}
                results = [m for m in messages if m.role == 'tool']
                assert {'langbot_reply_files', 'knowledge'} <= tools, tools
                assert not any(f.startswith('agent.delegation.') or f == 'delegate_files' for f in tools)
                assert 'export_box_files' not in tools
                if not results:
                    assert instruction in message_text(messages[-1])
                    name, args = 'knowledge', {'action': 'search', 'query_text': 'commission rules'}
                elif len(results) == 1:
                    hit = json.loads(message_text(results[-1]))['results'][0]
                    assert hit['kb_id'] == E2E_KB_UUID
                    assert 'commission-v3 paid=5%' in hit['text'] and 'commission-v0' not in hit['text']
                    rule.set_result(hit['text'])
                    name, args = 'langbot_reply_files', {'file_ids': await verified_files}
                else:
                    assert len(results) == 2
                    done.set()
                    return 'Settlement completed'
                call = scripted_tool_call(tool_name=name, call_id=f'step-{len(results)}')
                call.tool_calls[0].function.arguments = json.dumps(args)
                return call
            except Exception as exc:
                errors.append(exc)
                done.set()
                raise

        from langbot_plugin.api.entities.builtin.provider.message import MessageChunk

        async def stream(*args, **kwargs):
            message = await fake.invoke_llm(*args, **kwargs)
            yield MessageChunk(role='assistant', content=message.content, tool_calls=message.tool_calls, is_final=True)

        fake.invoke_llm_stream = stream
        fake.queue_llm_responses(respond, respond)
        async with AsyncExitStack() as stack:
            if verify_box:
                from tests.utils.box import docker_box

                box = await stack.enter_async_context(docker_box(ap, local_agent.root / 'workbook-box'))
            client = stack.enter_context(httpx.Client(base_url=f'http://127.0.0.1:{local_agent.port}', timeout=110))
            node = connected_node(
                client, local_agent.root, ('opencode', 'opencode'), peer_script='commission_acp_peer.py'
            )
            root, headers, runner, _ = await asyncio.to_thread(node.__enter__)
            stack.push_async_callback(asyncio.to_thread, node.__exit__, None, None, None)
            bot, parent, child, manager = await asyncio.to_thread(_setup, client, headers, runner, feishu)
            response = await asyncio.to_thread(client.post, f'/bots/{bot}', json=payload)
            assert response.status_code == 200
            async with asyncio.timeout(75):
                while not done.is_set():
                    if rule.done() and not verified_files.done():
                        step, published = await _host_step(
                            ap, parent, child, manager, instruction + '\n' + rule.result(), observed
                        )
                        if verify_box:
                            checked = await _verify_in_box(ap, box, fake, step.caller, published, observed)
                        else:
                            result = await ap.artifact_service.read(step.caller, published)
                            checked = result['content']
                            with zipfile.ZipFile(io.BytesIO(checked)) as book:
                                sheet = ET.fromstring(book.read('xl/worksheets/sheet1.xml'))
                                assert [int(c.text) for c in sheet.findall('.//{*}v')] == [2, 300, 15]
                        observed['verified_sha256'] = hashlib.sha256(checked).hexdigest()
                        file_ids = await step.collect([published])
                        assert await step.collect([published]) == file_ids
                        fake.queue_llm_responses(respond)
                        verified_files.set_result(file_ids)
                    failed = await asyncio.to_thread(
                        journey_storage.rows,
                        local_agent.root,
                        "SELECT status_reason FROM agent_run WHERE status = 'failed'",
                    )
                    assert not failed, failed
                    await asyncio.sleep(0.1)
            if errors:
                raise errors[0]
            assert [c['query_text'] for c in kb.retrieve_calls] == ['commission rules']
            assert not decoy.retrieve_calls
            assert fake._invoke_count == (6 if verify_box else 3)
            [(target, uploaded)] = feishu.file_replies[replies_before:]
            first_reads = feishu.resource_requests.count(resource)
            assert first_reads == 1
            assert target in (message_id, group)
            filename, returned = feishu.uploads[uploaded]
            assert filename == 'commission.xlsx'
            [record] = (root / 'observed.jsonl').read_text().splitlines()
            assert json.loads(record) == [hashlib.sha256(raw).hexdigest(), hashlib.sha256(returned).hexdigest()]
            with zipfile.ZipFile(io.BytesIO(returned)) as book:
                sheet = ET.fromstring(book.read('xl/worksheets/sheet1.xml'))
                assert [int(cell.text) for cell in sheet.iter(f'{{{xlsx.SHEET}}}v')] == [2, 300, 15]
            assert not list(root.rglob('.lbctl-inbox-*'))
            observed.update(
                event=message_id,
                source_sha256=hashlib.sha256(raw).hexdigest(),
                received_sha256=hashlib.sha256(returned).hexdigest(),
                recipient=target,
                rule='commission-v3',
                published=1,
                replies=len(feishu.file_replies) - replies_before,
                executions=1,
                draft_visible=False,
                knowledge_calls=len(kb.retrieve_calls),
                source_reads=first_reads,
                inbox_clean=True,
                valid_orders=2,
                base=300,
                commission=15,
            )
            assert observed['received_sha256'] == observed['verified_sha256']
            async with asyncio.timeout(15):
                while (await ap.agent_run_orchestrator.handoffs.store.get_run(observed['parent']))[
                    'status'
                ] != 'completed':
                    await asyncio.sleep(0.1)

            # A webhook ACK precedes conversion. Drain the replay before checking
            # the ledger and the external effects, even if the adapter skips I/O.
            runtime_bot = await ap.platform_mgr.get_bot_by_uuid(step.caller, bot)
            response = await asyncio.to_thread(client.post, f'/bots/{bot}', json=payload)
            assert response.status_code == 200
            async with asyncio.timeout(15):
                await asyncio.gather(*tuple(runtime_bot.adapter._webhook_tasks.pending))
            extra_reads = feishu.resource_requests.count(resource) - first_reads
            assert extra_reads in (0, 1)
            observed['replay_source_reads'] = extra_reads
            assert feishu.file_replies[replies_before:] == [(target, uploaded)]
            assert len(kb.retrieve_calls) == 1
            assert (root / 'observed.jsonl').read_text().splitlines() == [record]

    with local_agent_workspace(unused_tcp_port_factory, storage=journey_storage) as local_agent:
        local_agent.run(probe)
        rows = journey_storage.rows(local_agent.root, 'SELECT run_id, status FROM agent_run')
        ids = [observed['parent'], observed['child']]
        if verify_box:
            ids.append(observed['verifier'])
        assert dict(rows) == dict.fromkeys(ids, 'completed')
    observed['dispatch'] = 'host'
    observed['backend'] = journey_storage.backend
    observed['objects'] = journey_storage.verify_objects(
        observed['child'], observed['source_sha256'], observed['received_sha256']
    )
    record_testsuite_property(case, json.dumps(observed))
