from __future__ import annotations

import pytest

from tests.test_dify_modes import final_texts
from tests.test_native_parity_external import collect, ctx, kind, load_runner

RESOURCES = [
    {"position": 1, "dataset_name": "Handbook", "document_id": "d1", "document_name": "faq.md", "score": 0.9},
    {"position": 2, "dataset_name": "Handbook", "document_id": "d1", "document_name": "faq.md", "score": 0.8},
    {"position": 3, "dataset_name": "Policies", "document_id": "d2", "document_name": "refund.pdf", "score": 0.7},
]
FOOTER = "\n\n引用：\n1. faq.md (Handbook)\n2. refund.pdf (Policies)"


def _chat_client(metadata):
    class Client:
        def __init__(self, **kwargs):
            pass

        async def chat_messages(self, **kwargs):
            yield {"event": "message", "answer": "Refunds take ", "conversation_id": "c"}
            yield {"event": "message", "answer": "7 days.", "conversation_id": "c"}
            yield {"event": "message_end", "conversation_id": "c", "metadata": metadata}

    return Client()


@pytest.mark.parametrize("app_type", ["chat", "agent", "chatflow"])
@pytest.mark.parametrize("enabled", [False, True])
def test_message_end_retriever_resources_footer(app_type, enabled):
    with load_runner("dify-agent") as (_, runner):
        client = _chat_client({"retriever_resources": RESOURCES, "usage": {"total_tokens": 3}})
        context = ctx({"show-citations": enabled})
        results = collect(runner._run_chat_or_agent(context, client, {}, "hi", "user", "", [], app_type, False))
        expected = "Refunds take 7 days." + (FOOTER if enabled else "")
        assert final_texts(results) == [expected]
        assert kind(results[-1]) == "run.completed"


def test_no_resources_leaves_reply_unchanged():
    with load_runner("dify-agent") as (_, runner):
        client = _chat_client({"retriever_resources": []})
        results = collect(
            runner._run_chat_or_agent(ctx({"show-citations": True}), client, {}, "hi", "user", "", [], "chat", False)
        )
        assert final_texts(results) == ["Refunds take 7 days."]


def test_footer_is_capped_and_title_configurable():
    with load_runner("dify-agent") as (_, runner):
        many = [{"document_id": f"d{i}", "document_name": f"doc{i}.md"} for i in range(8)]
        client = _chat_client({"retriever_resources": many})
        context = ctx({"show-citations": True, "citations-title": "Sources:"})
        results = collect(runner._run_chat_or_agent(context, client, {}, "hi", "user", "", [], "chat", False))
        (text,) = final_texts(results)
        assert text.endswith("\n\nSources:\n1. doc0.md\n2. doc1.md\n3. doc2.md\n4. doc3.md\n5. doc4.md")


def test_full_run_with_option_on_through_mocked_client(monkeypatch):
    with load_runner("dify-agent") as (m, runner):
        monkeypatch.setattr(m, "AsyncDifyClient", lambda **kwargs: _chat_client({"retriever_resources": RESOURCES}))
        results = collect(runner.run(ctx({"api-key": "fixture", "app-type": "chat", "show-citations": True})))
        assert final_texts(results) == ["Refunds take 7 days." + FOOTER]


KNOWLEDGE_NODE = {
    "event": "node_finished",
    "data": {
        "node_type": "knowledge-retrieval",
        "outputs": {
            "result": [
                {
                    "title": "faq.md",
                    "metadata": {"document_id": "d1", "document_name": "faq.md", "dataset_name": "Handbook"},
                },
                {
                    "title": "faq.md",
                    "metadata": {"document_id": "d1", "document_name": "faq.md", "dataset_name": "Handbook"},
                },
            ]
        },
    },
}


@pytest.mark.parametrize("enabled", [False, True])
def test_workflow_knowledge_node_results_footer(enabled):
    with load_runner("dify-agent") as (_, runner):

        class Client:
            async def workflow_run(self, **kwargs):
                yield {"event": "workflow_started", "data": {"workflow_run_id": "w"}}
                yield KNOWLEDGE_NODE
                yield {"event": "workflow_finished", "data": {"outputs": {"text": "Answer"}}}

        results = collect(runner._run_workflow(ctx({"show-citations": enabled}), Client(), {}, "hi", "user", [], False))
        assert final_texts(results) == ["Answer" + ("\n\n引用：\n1. faq.md (Handbook)" if enabled else "")]


def test_chatflow_retriever_resources_override_knowledge_node():
    with load_runner("dify-agent") as (_, runner):

        class Client:
            async def chat_messages(self, **kwargs):
                yield {"event": "workflow_started", "data": {"workflow_run_id": "w"}}
                yield KNOWLEDGE_NODE
                yield {"event": "message", "answer": "Answer"}
                yield {"event": "node_finished", "data": {"node_type": "answer", "outputs": {"answer": "Answer"}}}
                yield {"event": "message_end", "metadata": {"retriever_resources": RESOURCES[2:]}}
                yield {"event": "workflow_finished", "data": {"outputs": {"answer": "Answer"}}}

        results = collect(
            runner._run_chat_or_agent(
                ctx({"show-citations": True}), Client(), {}, "hi", "user", "", [], "chatflow", False
            )
        )
        assert final_texts(results) == ["Answer\n\n引用：\n1. refund.pdf (Policies)"]
