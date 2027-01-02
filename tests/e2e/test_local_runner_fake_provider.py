"""E2E coverage for the official Local Agent runner and real SDK Runtime.

These tests start the real LangBot application and the real SDK Plugin Runtime,
load the in-tree official ``plugins/Runner/LocalAgent`` plugin, and verify Local Agent paths
that must cross Host run-scoped APIs without calling any external provider.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest

from langbot.pkg.agent.runner.run_context import run_context
from tests.e2e.utils.local_agent import (
    E2E_KB_UUID,
    E2E_TOOL_NAME,
    FAKE_MODEL_UUID,
    FakeToolManager,
    LOCAL_RUNNER_ID,
    content_text,
    inject_fake_tools,
    inject_knowledge_base,
    inject_llm_model,
    inject_mock_llm,
    make_binding,
    make_event,
    message_text,
    model_input_texts,
    run_turn,
    scripted_tool_call,
)

pytestmark = [pytest.mark.e2e, pytest.mark.local_agent]


@pytest.mark.contract('agent_ledger')
def test_local_runner_uses_host_fake_provider_and_persists_ledger(local_agent):
    """Local Agent should execute through Host APIs with a token-free fake provider."""

    async def _run_probe(ap):
        fake_requester = await inject_llm_model(ap)
        event = make_event(
            event_id='e2e-local-agent-event-001',
            conversation_id='e2e-local-agent-conversation',
            text='Say pong through the fake provider.',
        )
        messages = await run_turn(ap, event, make_binding())
        return messages, list(fake_requester._count_tokens_payloads)

    messages, token_payloads = local_agent.run(_run_probe)

    assert len(messages) == 1
    assert messages[0].role == 'assistant'
    assert content_text(messages[0].content) == 'Fake LLM response'
    assert token_payloads
    flattened_token_payloads = [item for payload in token_payloads for item in payload]
    assert any(item.get('role') == 'system' for item in flattened_token_payloads)
    assert any('Say pong through the fake provider.' in item.get('content', '') for item in flattened_token_payloads)

    with local_agent.ledger() as conn:
        run_row = conn.execute(
            'SELECT run_id, status, runner_id, status_reason FROM agent_run WHERE event_id = ?',
            ('e2e-local-agent-event-001',),
        ).fetchone()
        assert run_row is not None
        run_id, status, runner_id, status_reason = run_row
        assert status == 'completed'
        assert runner_id == LOCAL_RUNNER_ID
        assert status_reason == 'stop'

        event_rows = conn.execute(
            'SELECT sequence, type, data_json FROM agent_run_event WHERE run_id = ? ORDER BY sequence',
            (run_id,),
        ).fetchall()
        event_types = [row[1] for row in event_rows]
        assert event_types == ['message.completed', 'run.completed']
        assert 'Fake LLM response' in event_rows[0][2]

        transcript_rows = conn.execute(
            'SELECT role, content, run_id, runner_id FROM transcript WHERE conversation_id = ? ORDER BY seq',
            ('e2e-local-agent-conversation',),
        ).fetchall()
        assert [row[0] for row in transcript_rows] == ['user', 'assistant']
        assert transcript_rows[0][1] == 'Say pong through the fake provider.'
        assert transcript_rows[1][1] == 'Fake LLM response'
        assert transcript_rows[1][2] == run_id
        assert transcript_rows[1][3] == LOCAL_RUNNER_ID


@pytest.mark.shared_provider_concurrency
@pytest.mark.contract('shared_provider_concurrency')
def test_local_runner_shared_provider_counts_and_group_history(
    local_agent,
    mock_llm,
    monkeypatch,
):
    """Concurrent real counts must succeed without replacing the model/Host boundary."""
    monkeypatch.setenv('LITELLM_LOCAL_MODEL_COST_MAP', 'True')
    from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message

    backend = mock_llm({'gpt-4o': {'steps': [{'content': 'CONCURRENT_OK'}]}})

    async def probe(ap):
        real_requester = await inject_mock_llm(ap, backend)
        context = await ap.plugin_connector._current_execution_context()
        model = await ap.model_mgr.get_model_by_uuid(context, FAKE_MODEL_UUID)
        assert model.provider.requester is real_requester
        # Prepare the local encoding before making concurrency the variable.
        assert await real_requester.count_tokens(model, [Message(role='user', content='warm encoding')]) > 0
        count_tokens = real_requester.count_tokens
        barrier = asyncio.Barrier(2)
        admissions = active = peak = 0
        errors = []
        counted_inputs = []
        handle_error = real_requester._handle_litellm_error

        def observed_error(error):
            errors.append(str(error))
            return handle_error(error)

        monkeypatch.setattr(real_requester, '_handle_litellm_error', observed_error)

        async def observed_count(model, messages, *args, **kwargs):
            nonlocal admissions, active, peak
            admissions += 1
            active += 1
            peak = max(peak, active)
            counted_inputs.append(' '.join(message_text(message) for message in messages))
            try:
                # Hold the first two callers together, not the tokenizer threads.
                if admissions <= 2:
                    await asyncio.wait_for(barrier.wait(), 10)
                return await count_tokens(model, messages, *args, **kwargs)
            except Exception as exc:
                errors.append(str(exc))
                raise
            finally:
                active -= 1

        monkeypatch.setattr(real_requester, 'count_tokens', observed_count)

        async def conversation(index, turn):
            token = f'{turn * 100 + index:032x}'
            previous = 'none' if turn == 1 else f'{100 + index:032x}'
            text = f'LB_GROUP=shared-{index} LB_TURN={turn} LB_TOKEN={token} LB_PREVIOUS={previous}'
            event = make_event(
                event_id=f'e2e-shared-provider-{index}-{turn}',
                conversation_id=f'e2e-shared-provider-{index}',
                text=text,
            )
            # Platform ingress supplies structured text for durable history.
            event.input.contents = [ContentElement.from_text(text)]
            messages = await run_turn(
                ap,
                event,
                make_binding(binding_id=f'e2e-shared-provider-binding-{index}', allowed_tool_names=[]),
            )
            assert len(messages) == 1
            assert content_text(messages[0].content) == f'CONCURRENT_OK GROUP_ACK={token}'

        for turn in (1, 2):
            results = await asyncio.wait_for(
                asyncio.gather(*(conversation(index, turn) for index in range(8)), return_exceptions=True),
                120,
            )
            assert not errors, errors
            mock_errors = [row.get('error') for row in backend.records() if row.get('status') != 200]
            assert not any(isinstance(result, BaseException) for result in results), (results, mock_errors)
        assert peak >= 2
        for turn in (1, 2):
            for index in range(8):
                marker = f'LB_TOKEN={turn * 100 + index:032x} '
                assert any(marker in text for text in counted_inputs)
        logs = await ap.plugin_connector.get_plugin_logs('langbot-team', 'LocalAgent', limit=1000, level='WARNING')
        assert not any('using conservative local estimates' in entry['text'] for entry in logs), logs

    local_agent.run(probe)

    with local_agent.ledger() as connection:
        rows = connection.execute(
            "SELECT event_id, run_id, status FROM agent_run WHERE event_id LIKE 'e2e-shared-provider-%'"
        ).fetchall()
        assert len(rows) == len({event_id for event_id, _, _ in rows}) == 16
        assert all(status == 'completed' for _, _, status in rows)
        for _, run_id, _ in rows:
            assert connection.execute(
                "SELECT count(*) FROM agent_run_event WHERE run_id=? AND type='run.completed'", (run_id,)
            ).fetchone() == (1,)
    requests = backend.records(expected=16)
    assert len(requests) == 16
    assert all(row['status'] == 200 and row['response_complete'] for row in requests)


@pytest.mark.contract('agent_tools')
def test_local_runner_concurrent_tools_during_sqlite_image_refresh(local_agent, monkeypatch):
    async def probe(ap):
        from langbot.pkg.persistence.resource_urls import refresh_images
        from langbot.pkg.platform.adapters.aiocqhttp.image_urls import OneBotImageURLs

        fake = await inject_llm_model(ap)

        def respond(*, messages, **kwargs):
            if any(message.role == 'tool' for message in messages):
                return 'Concurrent tool loop completed'
            return scripted_tool_call()

        fake.queue_llm_responses(*([respond] * 8))
        manager = inject_fake_tools(ap, monkeypatch)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def action(name, **params):
            assert name == 'get_version_info'
            entered.set()
            await release.wait()
            return {'app_name': 'standard'}

        peer = SimpleNamespace(closed=False, call_action=action)
        peer.image_urls = OneBotImageURLs(peer)
        engine = ap.persistence_mgr.get_db_engine()
        refresh = asyncio.create_task(
            refresh_images(
                engine, peer, [{'type': 'Image', 'image_id': 'image.jpg', 'url': 'https://example.com/image.jpg'}]
            )
        )

        async def conversation(index):
            return await run_turn(
                ap,
                make_event(
                    event_id=f'e2e-sqlite-concurrent-{index}',
                    conversation_id=f'e2e-sqlite-conversation-{index}',
                    text='Use the lookup tool before answering.',
                ),
                make_binding(
                    binding_id=f'e2e-sqlite-binding-{index}',
                    allowed_tool_names=[E2E_TOOL_NAME],
                    runner_config={'max-tool-iterations': 2, 'tool-execution-mode': 'serial'},
                ),
            )

        try:
            await asyncio.wait_for(entered.wait(), 5)
            results = await asyncio.wait_for(asyncio.gather(*(conversation(index) for index in range(4))), 120)
            assert len(manager.calls) == 4
            assert all(len(messages) == 1 for messages in results)
            assert all(content_text(messages[0].content) == 'Concurrent tool loop completed' for messages in results)
        finally:
            release.set()
            await refresh

    local_agent.run(probe)
    with local_agent.ledger() as connection:
        runs = connection.execute(
            "SELECT status FROM agent_run WHERE event_id LIKE 'e2e-sqlite-concurrent-%'"
        ).fetchall()
        assert runs == [('completed',)] * 4
        assert connection.execute(
            'SELECT count(*) FROM agent_run_event JOIN agent_run USING (run_id) '
            "WHERE event_id LIKE 'e2e-sqlite-concurrent-%' AND type = 'tool.call.completed'"
        ).fetchone() == (4,)


@pytest.mark.contract('agent_tools')
def test_progress_renews_local_agent_tool_loop(local_agent, mock_llm, monkeypatch):
    monkeypatch.setenv('LITELLM_LOCAL_MODEL_COST_MAP', 'True')
    call = {'name': E2E_TOOL_NAME, 'arguments': {'query': 'alpha'}}
    scenario = {
        'delay_seconds': 2,
        'steps': [
            {'tool_calls': [call]},
            {'expect_tool_output': 'tool-result:alpha', 'tool_calls': [call]},
            {'expect_tool_output': 'tool-result:alpha', 'content': 'RENEWED_OK'},
        ],
    }
    backend = mock_llm({'gpt-4o': scenario})

    async def probe(ap):
        await inject_mock_llm(ap, backend)
        tools = inject_fake_tools(ap, monkeypatch)
        event = make_event(event_id='renewal', conversation_id='renewal', text='Look up alpha twice.')
        binding = make_binding(allowed_tool_names=[E2E_TOOL_NAME], runner_config={'timeout': 5})
        started = time.time()
        messages = await run_turn(ap, event, binding)
        assert content_text(messages[-1].content) == 'RENEWED_OK'
        assert len(tools.calls) == 2
        assert time.time() > started + 5
        with local_agent.ledger() as conn:
            status, deadline = conn.execute(
                "SELECT status, unixepoch(deadline_at) FROM agent_run WHERE event_id='renewal'"
            ).fetchone()
        assert status == 'completed' and deadline > started + 5

    local_agent.run(probe)


@pytest.mark.contract('agent_tools')
def test_local_runner_executes_authorized_tool_loop_through_host_action(local_agent, monkeypatch):
    """Local Agent should execute a model tool call through Host CALL_TOOL and finish."""

    async def _run_probe(ap):
        fake_requester = await inject_llm_model(ap)
        fake_requester.queue_llm_responses(
            scripted_tool_call(),
            'Tool loop final answer after tool-result:alpha',
        )
        tool_mgr = inject_fake_tools(ap, monkeypatch)

        event = make_event(
            event_id='e2e-local-agent-tool-event-001',
            conversation_id='e2e-local-agent-tool-conversation',
            text='Use the e2e lookup tool before answering.',
        )
        binding = make_binding(
            binding_id='e2e-local-agent-tool-binding',
            allowed_tool_names=[E2E_TOOL_NAME],
            runner_config={
                'max-tool-iterations': 2,
                'tool-execution-mode': 'serial',
            },
        )
        messages = await run_turn(ap, event, binding)
        return messages, tool_mgr.calls, model_input_texts(fake_requester)

    messages, tool_calls, invoke_payload_texts = local_agent.run(_run_probe)

    assert len(messages) == 1
    assert content_text(messages[0].content) == 'Tool loop final answer after tool-result:alpha'
    assert tool_calls == [{'name': E2E_TOOL_NAME, 'parameters': {'query': 'alpha'}}]
    assert any('tool-result:alpha' in text for text in invoke_payload_texts[-1])

    with local_agent.ledger() as conn:
        run_row = conn.execute(
            'SELECT run_id, status, status_reason FROM agent_run WHERE event_id = ?',
            ('e2e-local-agent-tool-event-001',),
        ).fetchone()
        assert run_row is not None
        run_id, status, status_reason = run_row
        assert status == 'completed'
        assert status_reason == 'stop'

        event_rows = conn.execute(
            'SELECT type, data_json FROM agent_run_event WHERE run_id = ? ORDER BY sequence',
            (run_id,),
        ).fetchall()
        event_types = [row[0] for row in event_rows]
        assert event_types == [
            'tool.call.started',
            'tool.call.completed',
            'message.completed',
            'run.completed',
        ]
        assert E2E_TOOL_NAME in event_rows[0][1]
        assert 'tool-result:alpha' in event_rows[1][1]


@pytest.mark.contract('agent_rag')
def test_local_runner_retrieves_authorized_rag_context_through_host_action(local_agent):
    """Local Agent should retrieve configured KB context through Host RETRIEVE_KNOWLEDGE."""

    async def _run_probe(ap):
        fake_requester = await inject_llm_model(ap)
        fake_requester.queue_llm_responses('RAG final answer with RAG_SENTINEL')
        fake_kb = inject_knowledge_base(ap, 'RAG_SENTINEL Local Agent retrieved this deterministic chunk.')

        event = make_event(
            event_id='e2e-local-agent-rag-event-001',
            conversation_id='e2e-local-agent-rag-conversation',
            text='Answer with the retrieved RAG sentinel.',
        )
        binding = make_binding(
            binding_id='e2e-local-agent-rag-binding',
            allowed_kb_uuids=[E2E_KB_UUID],
            runner_config={
                'knowledge-bases': [E2E_KB_UUID],
                'retrieval-top-k': 1,
            },
        )
        messages = await run_turn(ap, event, binding)
        return messages, fake_kb.retrieve_calls, model_input_texts(fake_requester)

    messages, retrieve_calls, invoke_payload_texts = local_agent.run(_run_probe)

    assert len(messages) == 1
    assert content_text(messages[0].content) == 'RAG final answer with RAG_SENTINEL'
    assert retrieve_calls == [
        {
            'query_text': 'Answer with the retrieved RAG sentinel.',
            'settings': {
                'top_k': 1,
                'filters': {},
                'session_name': 'person_e2e-local-agent-rag-conversation',
                'bot_uuid': '',
                'sender_id': 'user-001',
            },
        }
    ]
    assert any(
        'RAG_SENTINEL Local Agent retrieved this deterministic chunk.' in text
        for payload_texts in invoke_payload_texts
        for text in payload_texts
    )

    with local_agent.ledger() as conn:
        run_row = conn.execute(
            'SELECT run_id, status FROM agent_run WHERE event_id = ?',
            ('e2e-local-agent-rag-event-001',),
        ).fetchone()
        assert run_row is not None
        run_id, status = run_row
        assert status == 'completed'
        event_types = [
            row[0]
            for row in conn.execute(
                'SELECT type FROM agent_run_event WHERE run_id = ? ORDER BY sequence',
                (run_id,),
            )
        ]
        assert event_types == ['message.completed', 'run.completed']


@pytest.mark.contract('agent_compaction')
def test_local_runner_compacts_history_and_persists_checkpoint(local_agent):
    """Local Agent should compact old Host history and write conversation checkpoint state."""

    async def _run_probe(ap):
        from langbot.pkg.agent.runner.transcript_store import TranscriptStore

        fake_requester = await inject_llm_model(ap)
        fake_requester.queue_llm_responses(
            'SUMMARY_SENTINEL compacted older history including HIST_SENTINEL',
            'Compaction final answer',
        )

        store = TranscriptStore(ap.persistence_mgr.get_db_engine())
        execution_context = await ap.plugin_connector._current_execution_context()
        for index in range(12):
            await store.append_transcript(
                transcript_id=None,
                event_id=f'e2e-local-agent-history-{index}',
                conversation_id='e2e-local-agent-compaction-conversation',
                workspace_id=execution_context.workspace_uuid,
                role='user' if index % 2 == 0 else 'assistant',
                content=(
                    f'HIST_SENTINEL-{index} This is intentionally long deterministic history for compaction. ' * 10
                ),
                thread_id='e2e-local-agent-thread',
                item_type='message',
            )

        event = make_event(
            event_id='e2e-local-agent-compaction-event-001',
            conversation_id='e2e-local-agent-compaction-conversation',
            text='Use compacted context and answer.',
        )
        binding = make_binding(
            binding_id='e2e-local-agent-compaction-binding',
            runner_config={
                'context-window-tokens': 900,
                'context-reserve-tokens': 300,
                'context-keep-recent-tokens': 160,
                'context-summary-tokens': 240,
                'context-history-fetch-limit': 20,
            },
        )
        messages = await run_turn(ap, event, binding)
        return messages, model_input_texts(fake_requester), fake_requester._invoke_count

    messages, invoke_payload_texts, invoke_count = local_agent.run(_run_probe)

    assert len(messages) == 1
    assert content_text(messages[0].content) == 'Compaction final answer'
    assert invoke_count == 2
    assert any('HIST_SENTINEL' in text for text in invoke_payload_texts[0])
    assert any('SUMMARY_SENTINEL compacted older history' in text for text in invoke_payload_texts[-1])

    with local_agent.ledger() as conn:
        run_row = conn.execute(
            'SELECT run_id, status FROM agent_run WHERE event_id = ?',
            ('e2e-local-agent-compaction-event-001',),
        ).fetchone()
        assert run_row is not None
        run_id, status = run_row
        assert status == 'completed'

        event_types = [
            row[0]
            for row in conn.execute(
                'SELECT type FROM agent_run_event WHERE run_id = ? ORDER BY sequence',
                (run_id,),
            )
        ]
        assert event_types == ['message.completed', 'run.completed']

        state_row = conn.execute(
            "SELECT value_json FROM runner_state WHERE state_key = 'runner.compaction.checkpoint'"
        ).fetchone()
        assert state_row is not None
        checkpoint = json.loads(state_row[0])
        assert checkpoint['schema_version'] == 'langbot.local_agent.compaction_checkpoint.v1'
        assert 'SUMMARY_SENTINEL compacted older history' in checkpoint['summary']
        assert checkpoint['conversation_id'] == 'e2e-local-agent-compaction-conversation'
        assert checkpoint['covers_until']
        assert checkpoint['tokens_before'] > 600


def _assert_tool_schemas_counted(requester):
    # The fixture records both sides of the SDK boundary. A messages-only
    # count must not pass just because the final answer has the sentinel.
    counted = [[part for part in payload if 'parameters' in part] for payload in requester._count_tokens_payloads]
    issued = [
        [dict(name=tool.name, description=tool.description, parameters=tool.parameters) for tool in call['funcs']]
        for call in requester._invoke_payloads
        if call['funcs']
    ]
    assert issued and all(names in counted for names in issued)


def test_local_runner_compacts_without_persisting_artifact_bytes(
    local_agent,
    capfd,
):
    """Native media reaches the model but never becomes ordinary history."""
    import base64

    from tests.utils.artifact_media import make_artifact_media

    image, _, pdf, _ = make_artifact_media('local-agent-compact')
    session = 'local-agent-artifact-compaction'
    media = (image, pdf)
    encoded = tuple(base64.b64encode(item.data) for item in media)
    assert all(len(value) > 256 for value in encoded)
    # Multiple interior probes catch partial leakage, even if a serialized
    # document is truncated or the leading payload is on a different DB page.
    signatures = {
        item.kind: tuple(value[start : start + 96] for start in range(64, len(value) - 95, 96))
        for item, value in zip(media, encoded, strict=True)
    }

    def assert_no_native_payload(label, value):
        data = value.encode() if isinstance(value, str) else value
        for kind, probes in signatures.items():
            assert not any(probe in data for probe in probes), f'{kind} payload leaked into {label}'

    def assert_messages_without_native_payload(label, messages):
        assert_no_native_payload(label, '\n'.join(message.model_dump_json() for message in messages))
        for message in messages:
            if isinstance(message.content, list):
                assert all(not part.image_base64 and not part.file_base64 for part in message.content), label

    async def probe(ap):
        from langbot.pkg.agent.runner.transcript_store import TranscriptStore
        from langbot.pkg.api.authz import Permission
        from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
        from langbot_plugin.api.entities.builtin.provider import message as provider_message

        fake = await inject_llm_model(ap)
        execution = await ap.plugin_connector._current_execution_context()
        request = RequestContext(
            instance_uuid=execution.instance_uuid,
            placement_generation=execution.placement_generation,
            request_id=session,
            auth_type='user-token',
            principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=session),
            workspace=WorkspaceContext(execution.workspace_uuid, None, None, frozenset(Permission)),
        )
        image_asset, pdf_asset = [
            await ap.artifact_service.create(request, item.filename, item.data, item.mime_type) for item in (image, pdf)
        ]
        for entry in (image_asset, pdf_asset):
            await ap.artifact_service.retain(request, entry['id'])

        agent = await ap.agent_service.create_agent(
            request,
            {
                'name': 'Artifact compaction probe',
                'kind': 'agent',
                'config': {
                    'runner': {'id': LOCAL_RUNNER_ID},
                    'runner_config': {
                        LOCAL_RUNNER_ID: {
                            'model': {'primary': FAKE_MODEL_UUID, 'fallbacks': []},
                            # Preserve the original message budget plus the fixture's eight tool schemas.
                            'context-window-tokens': 5700 + 1236,
                            'context-reserve-tokens': 400,
                            'context-keep-recent-tokens': 160,
                            'context-summary-tokens': 240,
                            'context-history-fetch-limit': 24,
                            'timeout': 60,
                        },
                    },
                    'allowed_platform_tools': [],
                    'allowed_tools': [],
                },
            },
        )

        def ask_for_native(**kwargs):
            messages = kwargs['messages']
            text = ' '.join(message_text(item) for item in messages)
            for document in (image_asset, pdf_asset):
                assert document['id'] in text
            assert_messages_without_native_payload('model input before an explicit read', messages)
            return provider_message.Message(
                role='assistant',
                content='',
                tool_calls=[
                    provider_message.ToolCall(
                        id=call_id,
                        type='function',
                        function=provider_message.FunctionCall(
                            name='langbot_read_input_attachment',
                            arguments=json.dumps({'ref': document['id'], 'mode': 'native'}),
                        ),
                    )
                    for call_id, document in (('native-image', image_asset), ('native-pdf', pdf_asset))
                ],
            )

        def verify_native_read(**kwargs):
            messages = kwargs['messages']
            model_parts = [
                (message.role, part)
                for message in messages
                if isinstance(message.content, list)
                for part in message.content
                if part.type in {'image_base64', 'file_base64'}
            ]
            assert sorted(part.type for _, part in model_parts) == ['file_base64', 'image_base64']
            by_type = {part.type: part for role, part in model_parts if role == 'user'}
            assert set(by_type) == {'image_base64', 'file_base64'}
            for item, kind in ((image, 'image_base64'), (pdf, 'file_base64')):
                part = by_type[kind]
                header, payload = getattr(part, kind).split(',', 1)
                assert header == f'data:{item.mime_type};base64'
                assert base64.b64decode(payload, validate=True) == item.data
            assert by_type['file_base64'].file_name == pdf.filename
            assert_messages_without_native_payload(
                'ordinary tool results beside native model-only media',
                [message for message in messages if message.role == 'tool'],
            )
            return 'References noted.'

        fake.queue_llm_responses(ask_for_native, verify_native_read)
        first = await ap.agent_service.debug_agent(
            request,
            agent['uuid'],
            {
                'conversation_id': session,
                'text': 'Keep the documents for the next turn.',
                'artifact_ids': [image_asset['id'], pdf_asset['id']],
            },
        )
        assert first['final_text'] == 'References noted.'
        boundary = fake._invoke_count
        assert boundary == 2
        tool_events = [event for event in first['execution_events'] if event['type'] == 'tool.call.completed']
        assert len(tool_events) == 2
        assert_no_native_payload('first-turn execution events', json.dumps(first['execution_events']))

        store = TranscriptStore(ap.persistence_mgr.get_db_engine())
        for index in range(12):
            await store.append_transcript(
                transcript_id=None,
                event_id=f'artifact-history-{index}',
                conversation_id=session,
                workspace_id=execution.workspace_uuid,
                role='user' if index % 2 == 0 else 'assistant',
                content=f'HISTORY PRESSURE {index}. Deterministic history for compaction. ' * 75,
                thread_id=None,
                item_type='message',
            )

        def ask_for_text(**kwargs):
            flattened = ' '.join(message_text(item) for item in kwargs['messages'])
            assert 'Compacted history without file payloads' in flattened
            assert pdf_asset['id'] in flattened and pdf.marker not in flattened
            return provider_message.Message(
                role='assistant',
                content='',
                tool_calls=[
                    provider_message.ToolCall(
                        id='read-after-compaction',
                        type='function',
                        function=provider_message.FunctionCall(
                            name='langbot_read_input_attachment',
                            arguments=json.dumps({'ref': pdf_asset['id'], 'mode': 'text'}),
                        ),
                    ),
                ],
            )

        def verify_tool_read(**kwargs):
            messages = kwargs['messages']
            tool_text = ' '.join(message_text(item) for item in messages if item.role == 'tool')
            assert pdf.marker in tool_text, tool_text[:250]
            assert image.marker not in tool_text
            return provider_message.Message(role='assistant', content='Text read after compaction.')

        fake.queue_llm_responses('Compacted history without file payloads.', ask_for_text, verify_tool_read)
        final = await ap.agent_service.debug_agent(
            request,
            agent['uuid'],
            {'conversation_id': session, 'text': 'Read the previous document.', 'artifact_ids': [pdf_asset['id']]},
        )
        assert final['final_text'] == 'Text read after compaction.'
        _assert_tool_schemas_counted(fake)
        payloads = model_input_texts(fake)
        assert 'HISTORY PRESSURE' in ' '.join(payloads[boundary])
        assert pdf.marker not in ' '.join(payloads[boundary])
        for index, invocation in enumerate(fake._invoke_payloads[boundary:]):
            label = 'compaction model input' if index == 0 else 'post-compaction model input'
            assert_messages_without_native_payload(label, invocation['messages'])
        assert_no_native_payload('second-turn execution events', json.dumps(final['execution_events']))
        for meta, fixture in ((image_asset, image), (pdf_asset, pdf)):
            saved = await ap.artifact_service.read(request, meta['id'])
            assert saved['content'] == fixture.data
            assert saved['metadata']['digest'] == fixture.sha256
        return first['event_id'], final['event_id'], [item['id'] for item in (image_asset, pdf_asset)]

    first_event, second_event, refs = local_agent.run(probe)
    with local_agent.ledger() as conn:
        rows = conn.execute(
            'SELECT value_json FROM runner_state WHERE runner_id = ? AND scope = ? '
            'AND conversation_id = ? AND state_key = ?',
            (LOCAL_RUNNER_ID, 'conversation', session, 'runner.compaction.checkpoint'),
        ).fetchall()
        assert len(rows) == 1
        checkpoint = json.loads(rows[0][0])
        assert checkpoint['conversation_id'] == session
        assert 'Compacted history without file payloads' in checkpoint['summary']
        run_ids = conn.execute(
            'SELECT run_id, status FROM agent_run WHERE event_id IN (?, ?)', (first_event, second_event)
        ).fetchall()
        assert len(run_ids) == 2 and all(status == 'completed' for _, status in run_ids)
        journal = conn.execute(
            'SELECT data_json, metadata_json FROM agent_run_event WHERE run_id IN (?, ?)',
            tuple(run_id for run_id, _ in run_ids),
        ).fetchall()
        assert journal
        transcript = conn.execute(
            'SELECT content, content_json, attachment_refs_json, metadata_json FROM transcript WHERE conversation_id = ?',
            (session,),
        ).fetchall()
        assert transcript
        assert_no_native_payload('run event journal', json.dumps(journal))
        assert_no_native_payload('conversation transcript', json.dumps(transcript))
        assert_no_native_payload('compaction checkpoint', rows[0][0])
        stored = dict(conn.execute('SELECT id, digest FROM artifacts WHERE id IN (?, ?)', refs))
        assert stored == {refs[0]: image.sha256, refs[1]: pdf.sha256}

        # Committed rows can still be in SQLite's WAL in the shared test suite.
        # Scan both durable files for payload leakage; query logical rows above
        # instead of relying on the checkpoint timing to find an artifact ID.
        db_path = local_agent.db_path
        files = [db_path, db_path.with_name(db_path.name + '-wal')]
        for file in files:
            if file.exists():
                assert_no_native_payload(file.name, file.read_bytes())
        for log in local_agent.root.rglob('*.log'):
            assert_no_native_payload(log.name, log.read_bytes())

    output = capfd.readouterr()
    assert_no_native_payload('captured Core logs', output.out + output.err)


@pytest.mark.contract('agent_multi_turn')
def test_local_runner_combines_rag_compaction_and_multi_turn_tool_loop(local_agent, monkeypatch):
    """Local Agent should preserve RAG, compressed history, and multi-turn tool results together."""

    async def _run_probe(ap):
        from langbot.pkg.agent.runner.transcript_store import TranscriptStore

        fake_requester = await inject_llm_model(ap)

        async def scripted_response(**kwargs):
            messages = kwargs['messages']
            text = '\n'.join(message_text(message) for message in messages)
            if 'context summarization assistant' in text or '<conversation>' in text:
                return 'SUMMARY_COMBO compacted older history including HIST_COMBO_SENTINEL and RAG_TOOL_COMBO_GOAL'
            if 'tool-result:alpha' not in text:
                return scripted_tool_call(call_id='call-combo-alpha', query='alpha')
            if 'tool-result:beta' not in text:
                return scripted_tool_call(call_id='call-combo-beta', query='beta')
            assert 'langbot_read_run_file' not in {tool.name for tool in kwargs['funcs']}
            assert 'RAG_SENTINEL Local Agent retrieved this deterministic chunk.' in text
            assert 'SUMMARY_COMBO compacted older history' in text
            assert 'tool-result:alpha' in text
            assert 'tool-result:beta' in text
            assert 'current combo request must survive' in text
            return 'COMBO_FINAL RAG_SENTINEL HIST_COMBO_SENTINEL tool-result:alpha tool-result:beta'

        fake_requester.queue_llm_responses(*(scripted_response for _ in range(20)))
        tool_mgr = inject_fake_tools(ap, monkeypatch)
        fake_kb = inject_knowledge_base(ap, 'RAG_SENTINEL Local Agent retrieved this deterministic chunk.')

        store = TranscriptStore(ap.persistence_mgr.get_db_engine())
        execution_context = await ap.plugin_connector._current_execution_context()
        for index in range(16):
            await store.append_transcript(
                transcript_id=None,
                event_id=f'e2e-local-agent-combo-history-{index}',
                conversation_id='e2e-local-agent-combo-conversation',
                workspace_id=execution_context.workspace_uuid,
                role='user' if index % 2 == 0 else 'assistant',
                content=(
                    f'HIST_COMBO_SENTINEL-{index} RAG_TOOL_COMBO_GOAL '
                    'This old message intentionally creates pressure for combo compaction. ' * 8
                ),
                thread_id='e2e-local-agent-thread',
                item_type='message',
            )

        event = make_event(
            event_id='e2e-local-agent-combo-event-001',
            conversation_id='e2e-local-agent-combo-conversation',
            text='current combo request must survive; use RAG and tools before answering.',
        )
        binding = make_binding(
            binding_id='e2e-local-agent-combo-binding',
            allowed_tool_names=[E2E_TOOL_NAME],
            allowed_kb_uuids=[E2E_KB_UUID],
            runner_config={
                'knowledge-bases': [E2E_KB_UUID],
                'retrieval-top-k': 1,
                'max-tool-iterations': 4,
                'tool-execution-mode': 'serial',
                # Reserve 1,504 JSON characters at four chars/token for the lookup and knowledge schemas.
                'context-window-tokens': 1050 + 376,
                'context-reserve-tokens': 300,
                'context-keep-recent-tokens': 140,
                'context-summary-tokens': 260,
                'context-history-fetch-limit': 25,
            },
        )
        messages = await run_turn(ap, event, binding)
        _assert_tool_schemas_counted(fake_requester)
        return (
            messages,
            tool_mgr.calls,
            fake_kb.retrieve_calls,
            model_input_texts(fake_requester),
            fake_requester._invoke_count,
        )

    messages, tool_calls, retrieve_calls, invoke_payload_texts, invoke_count = local_agent.run(_run_probe)

    assert len(messages) == 1
    assert content_text(messages[0].content) == (
        'COMBO_FINAL RAG_SENTINEL HIST_COMBO_SENTINEL tool-result:alpha tool-result:beta'
    )
    assert tool_calls == [
        {'name': E2E_TOOL_NAME, 'parameters': {'query': 'alpha'}},
        {'name': E2E_TOOL_NAME, 'parameters': {'query': 'beta'}},
    ]
    assert retrieve_calls == [
        {
            'query_text': 'current combo request must survive; use RAG and tools before answering.',
            'settings': {
                'top_k': 1,
                'filters': {},
                'session_name': 'person_e2e-local-agent-combo-conversation',
                'bot_uuid': '',
                'sender_id': 'user-001',
            },
        }
    ]
    assert invoke_count >= 4
    assert any(
        'RAG_SENTINEL Local Agent retrieved this deterministic chunk.' in text
        for payload_texts in invoke_payload_texts
        for text in payload_texts
    )
    assert any('SUMMARY_COMBO compacted older history' in text for text in invoke_payload_texts[-1])
    assert any('tool-result:alpha' in text for text in invoke_payload_texts[-1])
    assert any('tool-result:beta' in text for text in invoke_payload_texts[-1])
    assert any('current combo request must survive' in text for text in invoke_payload_texts[-1])

    with local_agent.ledger() as conn:
        run_row = conn.execute(
            'SELECT run_id, status, status_reason FROM agent_run WHERE event_id = ?',
            ('e2e-local-agent-combo-event-001',),
        ).fetchone()
        assert run_row is not None
        run_id, status, status_reason = run_row
        assert status == 'completed'
        assert status_reason == 'stop'

        event_rows = conn.execute(
            'SELECT type, data_json FROM agent_run_event WHERE run_id = ? ORDER BY sequence',
            (run_id,),
        ).fetchall()
        event_types = [row[0] for row in event_rows]
        assert event_types == [
            'tool.call.started',
            'tool.call.completed',
            'tool.call.started',
            'tool.call.completed',
            'message.completed',
            'run.completed',
        ]
        assert 'tool-result:alpha' in event_rows[1][1]
        assert 'tool-result:beta' in event_rows[3][1]
        assert 'COMBO_FINAL' in event_rows[4][1]

        state_rows = conn.execute(
            "SELECT value_json FROM runner_state WHERE state_key = 'runner.compaction.checkpoint'"
        ).fetchall()
        checkpoints = [json.loads(row[0]) for row in state_rows]
        checkpoint = next(
            (item for item in checkpoints if item.get('conversation_id') == 'e2e-local-agent-combo-conversation'),
            None,
        )
        assert checkpoint is not None
        assert checkpoint['conversation_id'] == 'e2e-local-agent-combo-conversation'
        assert 'SUMMARY_COMBO compacted older history' in checkpoint['summary']


@pytest.mark.parametrize(
    'scenario',
    [
        'read_only',
        'unrelated_exec',
        'normal',
        'repair',
        'streaming',
        'tool_limit',
        'cleanup',
        'invalid',
        'timeout',
        'cancelled',
        'no_export',
    ],
)
@pytest.mark.contract('agent_box')
def test_local_runner_owns_box_reuse_and_explicit_files(
    local_agent,
    capfd,
    scenario,
):
    """Real plugin RPC and Docker sandbox, with only the model scripted."""
    import base64
    from unittest.mock import AsyncMock

    repair_export = scenario in {'repair', 'streaming', 'tool_limit', 'cancelled'}
    from langbot_plugin.api.entities.builtin.runner.input import InputAttachment
    from langbot.pkg.box.binding import binding_for
    from langbot.pkg.box.runner import RunnerBoxService
    from tests.utils.box import docker_box

    class ToolManager(FakeToolManager):
        def __init__(self, box):
            super().__init__()
            self.box = box
            self.bindings = []
            self.outboxes = []
            self.calls_by_run = {}
            self.queries = []

        async def get_resolved_tool_catalog(self, *args, **kwargs):
            return [{'name': 'exec', 'source': 'native', 'source_id': None}]

        async def get_tool_schema(self, context, tool_name, source_ref=None):
            return 'Copy the input into the output directory.', {
                'type': 'object',
                'properties': {'query': {'type': 'string'}},
                'required': ['query'],
            }

        async def execute_func_call(self, name, parameters, query=None, source_ref=None):
            self.queries.append(query)
            binding = binding_for(query)
            self.bindings.append((binding.session_id, binding.run_id))
            if scenario == 'unrelated_exec':
                result = await self.box.execute_tool({'command': 'printf unrelated'}, query)
                assert result['ok'] and result['stdout'] == 'unrelated'
                assert not binding.imported and not binding.import_scopes
                return result
            source = run_context(query).ensure_box().file_plan.inputs['att-1']
            outbox = f'/workspace/outbox/{binding.io_scope}'
            self.outboxes.append(outbox)
            self.calls_by_run[binding.run_id] = self.calls_by_run.get(binding.run_id, 0) + 1
            if self.calls_by_run[binding.run_id] == 1:
                assert not binding.imported
                assert parameters['query'] == source
            # Shell arguments are Host-issued paths, never model input.
            import shlex

            extra = f' && printf KEEP > {shlex.quote(outbox + "/keep.txt")}'
            if repair_export and self.calls_by_run[binding.run_id] == 1:
                extra += f' && printf 1234567890123456789012345 > {shlex.quote(outbox + "/answer.txt")}'
            result = await self.box.execute_tool(
                {
                    'command': (
                        f'cp {shlex.quote(source)} {shlex.quote(outbox + "/answer.txt")} && '
                        f"stat -c '%u %a' {shlex.quote(outbox)} {shlex.quote(outbox + '/answer.txt')}" + extra
                    )
                },
                query,
            )
            assert result['ok'], result
            assert set(binding.imported) == {'att-1'}
            assert binding.imported['att-1']['path'] == source
            ownership = result['stdout'].strip().splitlines()
            assert ownership[-1] == '0 600', ownership
            if len(self.calls_by_run) == 2:
                assert ownership[0] == '0 700', ownership
            with capfd.disabled():
                print(f'Core uid={os.geteuid()}; LocalAgent Docker ownership: {ownership}', flush=True)
            return result

    async def probe(ap):
        async with docker_box(ap, local_agent.root / 'box-files') as box:
            await exercise(ap, box)

    async def exercise(ap, box):
        import shlex

        if repair_export:
            box.ATTACHMENT_MAX_BYTES = 8
        collect = box.collect_selected_files
        export_calls = []

        async def observed_collect(query, paths):
            run_id = binding_for(query).run_id
            export_calls.append(run_id)
            if scenario == 'cancelled' and export_calls.count(run_id) == 2:
                from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore

                row = await RunLedgerStore(ap.persistence_mgr.get_db_engine()).request_cancel(
                    run_id=run_id,
                    status_reason='cancel during export recovery',
                )
                assert row is not None
                await asyncio.sleep(10)
                raise RuntimeError('Cancelled export must not resume generation')
            if scenario == 'invalid':
                from langbot.pkg.box.export_errors import export_error

                raise export_error('invalid_response')
            if scenario == 'timeout':
                await asyncio.sleep(6)
                raise TimeoutError('Injected stalled export')
            return await collect(query, paths)

        box.collect_selected_files = observed_collect
        if scenario == 'cleanup':
            # A failed best-effort cleanup leaves successfully accepted files.
            box.clear_selected_files = AsyncMock(
                return_value='Files accepted, but cleanup failed; do not repeat delivery.'
            )
        manager = ToolManager(box)
        ap.tool_mgr = manager
        fake = await inject_llm_model(ap)
        if scenario in {'read_only', 'unrelated_exec'}:
            event = make_event(event_id='read-only', conversation_id='read-only', text='Read this attachment.')
            event.input.attachments = [
                InputAttachment(type='file', name='input.txt', content=base64.b64encode(b'body-marker').decode())
            ]
            reader = scripted_tool_call('langbot_read_input_attachment', call_id='read')
            reader.tool_calls[0].function.arguments = json.dumps({'ref': 'att-1'})
            fake.queue_llm_responses(reader if scenario == 'read_only' else scripted_tool_call('exec'), 'Done.')
            binding = make_binding(
                allowed_tool_names=['exec'], runner_config={'box-enabled': True, 'box-session-id-template': '{run_id}'}
            )
            await run_turn(ap, event, binding)
            first, second = model_input_texts(fake)
            assert 'body-marker' not in ''.join(first)
            assert ('body-marker' if scenario == 'read_only' else 'unrelated') in second[-1]
            assert 'prepare_box_attachments' not in str(fake._last_funcs)
            assert 'exec' in str(fake._last_funcs)
            context = await ap.plugin_connector._current_execution_context()
            status = await RunnerBoxService(box).status(context)
            used = int(scenario == 'unrelated_exec')
            assert status['used'] == used and status['remaining'] == 1 - used, status
            return
        if scenario == 'streaming':
            from langbot_plugin.api.entities.builtin.provider.message import MessageChunk

            async def scripted_stream(*args, **kwargs):
                message = await fake.invoke_llm(*args, **kwargs)
                yield MessageChunk(
                    role='assistant', content=message.content, tool_calls=message.tool_calls, is_final=True
                )

            fake.invoke_llm_stream = scripted_stream
        original_cleanup = box.cleanup_run_files
        pre_cleanup_outbox_files = []

        async def observed_cleanup(query):
            bound = binding_for(query, allow_closed=True)
            outbox_dir = f'/workspace/outbox/{bound.io_scope}'
            inspection = await box.execute_in_context(
                context,
                {
                    'cmd': f'ls -A {shlex.quote(outbox_dir)}',
                    'session_id': bound.session_id,
                },
            )
            pre_cleanup_outbox_files.append((inspection.ok, set(inspection.stdout.split()) if inspection.ok else set()))
            return await original_cleanup(query)

        box.cleanup_run_files = observed_cleanup
        context = await ap.plugin_connector._current_execution_context()

        async def assert_retained():
            assert pre_cleanup_outbox_files, 'Expected run cleanup hook to inspect outbox before teardown'
            ok, files = pre_cleanup_outbox_files[-1]
            assert ok and 'answer.txt' in files, (ok, files)
            post_cleanup = await box.execute_in_context(
                context,
                {
                    'cmd': f'test ! -e {shlex.quote(manager.outboxes[-1])}',
                    'session_id': manager.bindings[-1][0],
                },
            )
            assert post_cleanup.ok, post_cleanup

        try:
            for index in range(2):

                def export_call(**kwargs):
                    from langbot_plugin.api.entities.builtin.provider.message import FunctionCall, Message, ToolCall

                    return Message(
                        role='assistant',
                        content='',
                        tool_calls=[
                            ToolCall(
                                id=f'export-{len(export_calls)}',
                                type='function',
                                function=FunctionCall(
                                    name='export_box_files',
                                    arguments=json.dumps(
                                        {
                                            'paths': [manager.outboxes[-1] + '/answer.txt'],
                                        }
                                    ),
                                ),
                            )
                        ],
                    )

                def copy_input(messages, **kwargs):
                    # The first model turn has Host paths, without a setup call or attachment bytes.
                    text = message_text(messages[-1])
                    start = text.index('{"type": "langbot_input_attachments"')
                    plan, _ = json.JSONDecoder().raw_decode(text[start:])
                    paths = {item['ref']: item['sandbox_path'] for item in plan['attachments']}
                    assert paths['att-1'] != paths['att-2']
                    assert plan['outbox'].startswith('/workspace/outbox/')
                    return scripted_tool_call('exec', query=paths['att-1'])

                fake.queue_llm_responses(copy_input)
                if scenario == 'no_export':
                    fake.queue_llm_responses('Created the file without exporting it.')
                else:
                    fake.queue_llm_responses(export_call)
                    if scenario in {'repair', 'streaming', 'cancelled'}:
                        fake.queue_llm_responses(scripted_tool_call('exec', call_id='repair'), export_call)
                    elif scenario in {'cleanup', 'tool_limit'}:
                        fake.queue_llm_responses(export_call)
                    if scenario == 'tool_limit':
                        fake.queue_llm_responses(export_call)
                    elif scenario not in {'invalid', 'timeout', 'cancelled'}:
                        fake.queue_llm_responses('File accepted.')
                event = make_event(
                    event_id=f'box-event-{index}',
                    conversation_id=f'box-conversation-{index}',
                    text='Copy this attachment into the outbox.',
                )
                event.input.attachments = [
                    InputAttachment(
                        type='file', name='input.txt', content=base64.b64encode(f'run-{index}'.encode()).decode()
                    ),
                    InputAttachment(type='file', name='input.txt', content=base64.b64encode(b'unrelated').decode()),
                ]
                binding = make_binding(
                    binding_id=f'box-binding-{index}',
                    allowed_tool_names=['exec'],
                    runner_config={'box-enabled': True, 'box-session-id-template': '{global}'},
                )
                binding.processor_type = 'pipeline'
                if scenario == 'streaming':
                    event.delivery.supports_streaming = True
                    binding.delivery_policy.enable_streaming = True
                if scenario == 'timeout':
                    binding.runner_config['timeout'] = 5
                if scenario == 'tool_limit':
                    binding.runner_config['max-tool-iterations'] = 3
                events = []

                async def observe(result):
                    events.append(result)
                    if scenario == 'cleanup' and result['type'] == 'run.completed':
                        query = manager.queries[-1]
                        assert len(run_context(query).outputs.exported) == 1
                        assert len(run_context(query).outputs.submitted) == 1

                from langbot.pkg.agent.runner.errors import RunnerExecutionError

                messages = []
                failure = None
                try:
                    async for message in ap.agent_run_orchestrator.run(
                        event,
                        binding,
                        adapter_context={'_execution_context': context, '_result_observer': observe},
                    ):
                        messages.append(message)
                except RunnerExecutionError as exc:
                    failure = exc
                terminals = [e for e in events if e['type'] in {'run.completed', 'run.failed'}]
                if scenario == 'timeout':
                    assert failure is not None and 'timed out' in str(failure)
                    assert not any(e['type'] in {'run.completed', 'message.completed'} for e in events)
                    assert not any(message.attachments for message in messages)
                    await assert_retained()
                    continue
                assert len(terminals) == 1, events
                if scenario in {'invalid', 'cancelled'}:
                    assert failure is not None
                    assert terminals[0]['type'] == 'run.failed', events
                    assert not any(e['type'] == 'message.completed' for e in events), events
                    assert not any(message.attachments for message in messages), messages
                    if scenario == 'cancelled':
                        assert terminals[0]['data']['code'] == 'cancelled'
                    else:
                        assert 'invalid attachment data' in terminals[0]['data']['error']
                    await assert_retained()
                    continue
                assert failure is None, failure
                assert terminals[0]['type'] == 'run.completed', events
                assert sum(e['type'] == 'message.completed' for e in events) == 1
                if scenario == 'streaming':
                    deltas = [e for e in events if e['type'] == 'message.delta']
                    assert deltas and all(not e['data'].get('file_ids') for e in deltas)
                output = [component for message in messages for component in (message.attachments or [])]
                if scenario in {'tool_limit', 'no_export'}:
                    assert not output, messages
                    await assert_retained()
                    if scenario == 'tool_limit':
                        assert any('limit' in message_text(message).lower() for message in messages)
                else:
                    assert len(output) == 1, messages
                    assert base64.b64decode(output[0].base64) == f'run-{index}'.encode()
                assert pre_cleanup_outbox_files, 'Expected run cleanup hook to inspect outbox before teardown'
                ok, files = pre_cleanup_outbox_files[-1]
                assert ok, (ok, files)
                expected_files = {'keep.txt'}
                if scenario in {'cleanup', 'tool_limit', 'no_export'}:
                    expected_files.add('answer.txt')
                assert files == expected_files
                post_cleanup = await box.execute_in_context(
                    context,
                    {
                        'cmd': f'test ! -e {shlex.quote(manager.outboxes[-1])}',
                        'session_id': manager.bindings[-1][0],
                    },
                )
                assert post_cleanup.ok, post_cleanup
                status = await RunnerBoxService(box).status(context)
                assert status['used'] == 1 and status['remaining'] == 0, status
            assert manager.bindings[0][0] == manager.bindings[-1][0]
            assert manager.bindings[0][1] != manager.bindings[-1][1]
            if repair_export:
                assert list(manager.calls_by_run.values()) == ([1, 1] if scenario == 'tool_limit' else [2, 2])
                feedback = [
                    text for payload in model_input_texts(fake) for text in payload if 'LANGBOT_EXPORT_V1:' in text
                ]
                assert feedback and all(
                    '"limit":8' in text.replace(' ', '') and '"actual":25' in text.replace(' ', '') for text in feedback
                )
                assert all(
                    'file_bytes' in text and 'answer.txt' in text and 'files_retained' in text for text in feedback
                )
            expected_exports = {
                'normal': 1,
                'repair': 2,
                'streaming': 2,
                'tool_limit': 2,
                'cleanup': 2,
                'invalid': 1,
                'timeout': 1,
                'cancelled': 2,
                'no_export': 0,
            }[scenario]
            assert len(export_calls) == 2 * expected_exports
            from langbot_plugin.box.errors import BoxCapacityExceededError

            with pytest.raises(BoxCapacityExceededError):
                await RunnerBoxService(box).acquire(context, {'reuse_key': 'different'})
        finally:
            if manager.bindings:
                # Only this fixture's temporary Workspace is mounted here.
                cleanup = await box.execute_in_context(
                    context,
                    {
                        'cmd': f'test ! -e /workspace/outbox || chown -hR {os.getuid()}:{os.getgid()} /workspace/outbox',
                        'session_id': manager.bindings[-1][0],
                    },
                )
                assert cleanup.exit_code == 0, cleanup

    local_agent.run(probe)


@pytest.mark.contract('agent_image_selection')
@pytest.mark.parametrize('with_knowledge', [False, True])
def test_local_runner_reads_only_selected_image(local_agent, with_knowledge, monkeypatch):
    import base64
    from unittest.mock import AsyncMock

    from langbot.pkg.agent.runner.run_inputs import RunInputs
    from langbot.pkg.box.runner import RunnerBoxService

    reads = []
    read = RunInputs.read_content
    bind = AsyncMock(side_effect=AssertionError('Reading an attachment must not start Box'))

    async def observed(self, ap, query, run_id, context, ref, **options):
        reads.append(ref)
        return await read(self, ap, query, run_id, context, ref, **options)

    monkeypatch.setattr(RunInputs, 'read_content', observed)
    monkeypatch.setattr(RunnerBoxService, 'bind', bind)

    from langbot_plugin.api.entities.builtin.runner.input import InputAttachment
    from tests.utils.artifact_media import make_artifact_media

    async def probe(ap):
        fake = await inject_llm_model(ap)
        images = [make_artifact_media(f'selected-{i}', seed=i)[0] for i in (1, 2)]
        event = make_event(
            event_id='select-image',
            conversation_id='select-image',
            text='Read only the second image. [attachment att-1: image] [attachment att-2: image]',
        )
        event.input.attachments = [
            InputAttachment(
                type='image', name=item.filename, mime_type=item.mime_type, content=base64.b64encode(item.data).decode()
            )
            for item in images
        ]
        if with_knowledge:
            inject_knowledge_base(ap, 'plain knowledge')

        def choose(**kwargs):
            names = {tool.name for tool in kwargs['funcs']}
            assert 'langbot_read_input_attachment' in names
            assert ('knowledge' in names) is with_knowledge
            text = ' '.join(map(message_text, kwargs['messages']))
            start = text.index('{"type": "langbot_input_attachments"')
            plan, _ = json.JSONDecoder().raw_decode(text[start:])
            refs = [item['ref'] for item in plan['attachments']]
            assert len(refs) == 2
            assert all(item.content not in str(kwargs['messages']) for item in event.input.attachments if item.content)
            call = scripted_tool_call('langbot_read_input_attachment', call_id='selected')
            call.tool_calls[0].function.arguments = json.dumps({'ref': refs[1], 'mode': 'native'})
            return call

        fake.queue_llm_responses(choose, 'Done.')
        binding = make_binding(
            allowed_kb_uuids=[E2E_KB_UUID] if with_knowledge else [],
            runner_config={
                'box-enabled': False,
                'knowledge-bases': [E2E_KB_UUID] if with_knowledge else [],
                'knowledge-tool-enabled': with_knowledge,
            },
        )
        await run_turn(ap, event, binding)
        assert reads == ['att-2']
        bind.assert_not_awaited()
        _assert_tool_schemas_counted(fake)
        first, second = fake._invoke_payloads
        for invocation, expected in ((first, []), (second, [images[1]])):
            parts = [
                part.image_base64
                for msg in invocation['messages']
                if isinstance(msg.content, list)
                for part in msg.content
                if part.type == 'image_base64'
            ]
            assert parts == [
                f'data:{item.mime_type};base64,{base64.b64encode(item.data).decode()}' for item in expected
            ]

    local_agent.run(probe)


@pytest.mark.contract('agent_pdf_fallback')
@pytest.mark.parametrize('phase', ['count', 'generate'])
def test_local_runner_retries_native_pdf_as_text(local_agent, phase):
    import base64

    from langbot_plugin.api.entities.builtin.runner.input import InputAttachment
    from langbot.pkg.provider.modelmgr.errors import RequesterError
    from tests.utils.artifact_media import text_pdf

    async def probe(ap):
        fake = await inject_llm_model(ap)
        count = fake.count_tokens
        marker = 'pdf-content-917'
        payload = base64.b64encode(text_pdf(marker)).decode()
        refused = []

        async def reject_native(**kwargs):
            if payload in str(kwargs['messages']):
                refused.append(True)
                raise RequesterError('PDF not accepted', code='unsupported_pdf_input', status_code=415)
            return await count(**kwargs)

        if phase == 'count':
            fake.count_tokens = reject_native
        event = make_event(event_id='pdf-fallback', conversation_id='pdf-fallback', text='Read the attached PDF.')
        event.input.attachments = [
            InputAttachment(type='file', name='note.pdf', mime_type='application/pdf', content=payload)
        ]
        call = scripted_tool_call('langbot_read_input_attachment', call_id='pdf-read')
        call.tool_calls[0].function.arguments = json.dumps({'ref': 'att-1', 'mode': 'native'})
        if phase == 'count':
            fake.queue_llm_responses(call, 'Done.')
        else:
            fake.queue_llm_responses(call, reject_native, 'Done.')
        await run_turn(ap, event, make_binding(runner_config={'box-enabled': False}))
        assert refused == [True]
        first, *attempts, retry = fake._invoke_payloads
        assert len(attempts) == int(phase == 'generate')
        if attempts:
            assert payload in str(attempts[0]['messages'])
        assert marker not in str(first['messages'])
        assert all(payload not in str(req['messages']) for req in (first, retry))
        results = [m for m in retry['messages'] if m.role == 'tool' and m.tool_call_id == 'pdf-read']
        assert len(results) == 1 and marker in str(results[0].content) and 'text_only' in str(results[0].content)

    local_agent.run(probe)


@pytest.mark.contract('agent_image_selection')
def test_qq_and_mixed_inputs_only_send_selected_bytes(local_agent, monkeypatch):
    """Convert QQ events and run the installed LocalAgent with an offline provider."""
    import base64
    import io
    import wave
    from unittest.mock import AsyncMock

    from langbot.libs.qq_official_api.qqofficialevent import QQOfficialEvent
    from langbot.pkg.agent.runner.run_inputs import RunInputs
    from langbot.pkg.box.runner import RunnerBoxService
    from langbot.pkg.pipeline.speech.speech import SpeechRecognitionStage
    from langbot.pkg.platform.adapters.qqofficial.event_converter import QQOfficialEventConverter
    from langbot.pkg.platform.botmgr import RuntimeBot
    from langbot.pkg.storage.artifacts import ArtifactError
    from langbot.pkg.utils import image
    from langbot_plugin.api.entities.builtin.pipeline.query import Query
    from langbot_plugin.api.entities.builtin.platform.events import MessageEvent
    from langbot_plugin.api.entities.builtin.platform import message as platform_message
    from langbot_plugin.api.entities.builtin.runner.input import InputAttachment
    from tests.utils.artifact_media import make_artifact_media

    png, _, pdf, _ = make_artifact_media('qq-selection')
    encoded = base64.b64encode(png.data).decode()
    image_uri = f'data:{png.mime_type};base64,{encoded}'
    download = AsyncMock(return_value=image_uri)
    monkeypatch.setattr(image, 'get_qq_official_image_base64', download)
    bind = AsyncMock(side_effect=AssertionError('Unexpected sandbox acquisition'))
    monkeypatch.setattr(RunnerBoxService, 'bind', bind)
    reads = []
    refusals = []
    read = RunInputs.read_content

    async def observed(self, ap, query, run_id, context, ref, **options):
        reads.append(ref)
        try:
            return await read(self, ap, query, run_id, context, ref, **options)
        except ArtifactError as exc:
            refusals.append((ref, exc.error_code))
            raise

    monkeypatch.setattr(RunInputs, 'read_content', observed)

    async def probe(ap):
        fake = await inject_llm_model(ap)
        binding = make_binding(runner_config={'box-enabled': False})

        async def select(event, selected, expected, payloads):
            reads.clear()
            refusals.clear()
            start = len(fake._invoke_payloads)

            def choose(**kwargs):
                assert 'langbot_read_input_attachment' in {tool.name for tool in kwargs['funcs']}
                text = '\n'.join(map(message_text, kwargs['messages']))
                plan, _ = json.JSONDecoder().raw_decode(text[text.index('{"type": "langbot_input_attachments"') :])
                assert [item['ref'] for item in plan['attachments']] == [f'att-{i + 1}' for i in range(len(payloads))]
                assert all(payload not in str(kwargs['messages']) for payload in payloads)
                call = scripted_tool_call('langbot_read_input_attachment', call_id='read')
                call.tool_calls[0].function.arguments = json.dumps({'ref': selected, 'mode': 'native'})
                return call

            fake.queue_llm_responses(choose, 'Done.')
            await run_turn(ap, event, binding)
            first, second = fake._invoke_payloads[start:]
            for invocation, wanted in ((first, []), (second, [expected] if expected else [])):
                media = [
                    part.image_base64 or part.file_base64
                    for msg in invocation['messages']
                    if isinstance(msg.content, list)
                    for part in msg.content
                    if part.type in ('image_base64', 'file_base64')
                ]
                assert media == wanted
            assert reads == [selected]
            # With no transcription service, native WAV reads are refused. No other file can substitute for it.
            assert refusals == ([] if expected else [(selected, 'artifact_read_unsupported')])
            assert all(
                payload not in str(second['messages']) for payload in payloads if payload not in (expected or '')
            )

        for kind in ('C2C_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE', 'GROUP_AT_MESSAGE_CREATE'):
            for caption in ('', 'look here'):
                key = f'{kind}-{int(bool(caption))}'
                raw = QQOfficialEvent(
                    t=kind,
                    d_id=key,
                    user_openid='user',
                    member_openid='member',
                    group_openid='group',
                    timestamp='2026-01-01T00:00:00+0000',
                    content=caption,
                    image_attachments='fixture.invalid/image.png',
                    content_type=png.mime_type,
                )
                converted = await QQOfficialEventConverter().target2yiri(raw)
                assert bool(converted.group) == kind.startswith('GROUP')
                assert any(isinstance(item, platform_message.At) for item in converted.message_chain) == raw.is_at_bot
                event = make_event(event_id=key, conversation_id=key, text='')
                event.input = RuntimeBot._build_agent_input(converted)
                assert '[attachment att-1: image]' in event.input.text
                assert ('look here' in event.input.text) == bool(caption)
                await select(event, 'att-1', image_uri, [encoded])
        assert download.await_count == 6

        audio = io.BytesIO()
        with wave.open(audio, 'wb') as wav:
            wav.setparams((1, 2, 8000, 0, 'NONE', ''))
            wav.writeframes(b'\x00\x00' * 160)
        payloads = [base64.b64encode(data).decode() for data in (pdf.data, png.data, audio.getvalue())]
        for selected, expected in [
            ('att-2', image_uri),
            ('att-1', 'data:application/pdf;base64,' + payloads[0]),
            ('att-3', None),
        ]:
            key = f'mixed-{selected}'
            event = make_event(event_id=key, conversation_id=key, text='Read one of the three files.')
            event.input.attachments = [
                InputAttachment(type='file', name=pdf.filename, mime_type=pdf.mime_type, content=payloads[0]),
                InputAttachment(type='image', name=png.filename, mime_type=png.mime_type, content=payloads[1]),
                InputAttachment(type='voice', name='voice.wav', mime_type='audio/wav', content=payloads[2]),
            ]
            await select(event, selected, expected, payloads)
        # With transcription enabled, only the ASR provider receives the WAV.
        ctx = await ap.plugin_connector._current_execution_context()
        transcript = 'Inspect just the image, please.'
        transcribe = AsyncMock(return_value=transcript)
        model = SimpleNamespace(execution_context=ctx, provider=SimpleNamespace(invoke_asr=transcribe))
        lookup = AsyncMock(return_value=model)
        monkeypatch.setattr(ap.model_mgr, 'get_asr_model_by_uuid', lookup)
        chain = platform_message.MessageChain(
            [
                platform_message.File(name=pdf.filename, base64=payloads[0]),
                platform_message.Voice(base64=payloads[2]),
                platform_message.Image(base64=payloads[1]),
            ]
        )
        query = Query(
            query_id=1,
            launcher_type='person',
            launcher_id='user',
            sender_id='user',
            message_event=MessageEvent(type='FriendMessage', message_chain=chain),
            message_chain=chain,
            variables={},
            pipeline_config={'speech': {'speech-recognition': {'enable': True, 'model': 'asr-fixture'}}},
        )
        query._execution_context = ctx
        stage = SpeechRecognitionStage(ap)
        await stage.initialize(query.pipeline_config)
        await stage.process(query, 'SpeechRecognitionStage')
        lookup.assert_awaited_once_with(ctx, 'asr-fixture')
        transcribe.assert_awaited_once_with(
            model=model, audio=audio.getvalue(), mime='audio/wav', execution_context=ctx
        )
        event = make_event(event_id='mixed-asr', conversation_id='mixed-asr', text='')
        event.input = RuntimeBot._build_agent_input(query)
        assert query.variables['voice_transcript'] == transcript
        assert [item.type for item in event.input.attachments] == ['file', 'image']
        await select(event, 'att-2', image_uri, payloads[:2])
        first, second = fake._invoke_payloads[-2:]
        assert transcript in ' '.join(map(message_text, first['messages']))
        assert all(payloads[2] not in str(call['messages']) for call in (first, second))
        bind.assert_not_awaited()
        _assert_tool_schemas_counted(fake)

    local_agent.run(probe)


def test_local_runner_keeps_authorized_tools_when_primary_rejects_them(local_agent, monkeypatch):
    """A tool refusal before output allows the configured fallback to complete the same task."""
    from langbot.pkg.provider.modelmgr.errors import RequesterError
    from tests.e2e.utils.local_agent import FAKE_PROVIDER_UUID

    async def probe(ap):
        fake = await inject_llm_model(ap)
        ctx = await ap.plugin_connector._current_execution_context()
        fallback = await ap.llm_model_service.create_llm_model(
            ctx,
            {'provider_uuid': FAKE_PROVIDER_UUID, 'name': 'backup', 'extra_args': {}, 'context_length': 8192},
            auto_set_to_default_pipeline=False,
        )
        try:
            mgr = inject_fake_tools(ap, monkeypatch)
            seen = []

            def respond(model, funcs, **kwargs):
                seen.append((model.model_entity.uuid, [tool.name for tool in funcs]))
                if model.model_entity.uuid == FAKE_MODEL_UUID:
                    raise RequesterError('Tool calls rejected', code='unsupported_tools', status_code=400)
                return scripted_tool_call() if not mgr.calls else 'Done.'

            fake.queue_llm_responses(respond, respond, respond)
            event = make_event(event_id='tools-fallback', conversation_id='tools-fallback', text='Look up alpha.')
            binding = make_binding(
                allowed_tool_names=[E2E_TOOL_NAME],
                runner_config={'model': {'primary': FAKE_MODEL_UUID, 'fallbacks': [fallback]}, 'box-enabled': False},
            )
            binding.resource_policy.allowed_model_uuids.append(fallback)
            result = await run_turn(ap, event, binding)
            assert [uuid for uuid, _ in seen] == [FAKE_MODEL_UUID, fallback, fallback]
            assert all(E2E_TOOL_NAME in names and 'exec' not in names for _, names in seen)
            assert mgr.calls == [{'name': E2E_TOOL_NAME, 'parameters': {'query': 'alpha'}}]
            assert message_text(result[-1]) == 'Done.'
            _assert_tool_schemas_counted(fake)
        finally:
            await ap.llm_model_service.delete_llm_model(ctx, fallback)

    local_agent.run(probe)
