"""A scheduled turn has no user message. Only the Host supplies its instruction and target."""

import pytest
from components.runner.default import DefaultRunner
from langbot_plugin.api.entities.builtin.provider.message import ContentElement
from langbot_plugin.api.entities.builtin.runner import RunnerContext


@pytest.fixture
def task():
    return RunnerContext.model_validate(
        {
            "run_id": "agent-run",
            "trigger": {"type": "schedule.triggered", "source": "scheduler"},
            "actor": {"actor_type": "system", "actor_id": "scheduler"},
            "event": {
                "event_id": "schedule:attempt",
                "event_type": "schedule.triggered",
                "source": "scheduler",
                "data": {
                    "schedule": {"run_uuid": "attempt"},
                    "instruction_author": "member",
                    "instruction": "汇总今天的工单",
                },
            },
            "conversation": {"conversation_id": "group_42"},
            "input": {},
            "resources": {},
            "runtime": {},
            "delivery": {"surface": "scheduler", "reply_target": {"target_type": "group", "target_id": "42"}},
            "config": {"api-key": "fixture", "base-prompt": "file fallback"},
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "agent", "chatflow", "workflow"])
async def test_schedule_reaches_dify_instead_of_file_fallback(task, mode, monkeypatch):
    task.config["app-type"] = mode
    calls = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def chat_messages(self, **kwargs):
            calls.append((kwargs["query"], kwargs["user"]))
            yield {"event": "message", "answer": "ok"}
            yield {"event": "message_end"}

        async def workflow_run(self, **kwargs):
            calls.append((kwargs["inputs"]["langbot_user_message_text"], kwargs["user"]))
            yield {"event": "workflow_finished", "data": {"outputs": {"summary": "ok"}}}

    monkeypatch.setattr("components.runner.default.AsyncDifyClient", Client)
    runner = object.__new__(DefaultRunner)
    results = [item async for item in runner.run(task)]
    assert calls == [("汇总今天的工单", "system_scheduler")]
    assert results[-1].type == "run.completed", results[-1].data
    assert task.input.to_text() == ""


def test_explicit_text_wins_and_pinned_context_does_not_hide_the_task(task):
    runner = object.__new__(DefaultRunner)
    task.input.contents = [ContentElement.from_text("MCP resource context selected by LangBot host:\nreport")]
    assert runner._get_input_text(task, "fallback") == "汇总今天的工单\n\n" + task.input.to_text()
    task.input.text = "explicit text"
    assert runner._get_input_text(task, "fallback") == "explicit text"


@pytest.mark.parametrize("invalid", ["event", "trigger", "actor", "attempt", "author", "instruction"])
def test_unrelated_or_incomplete_event_cannot_supply_query_or_identity(task, invalid):
    runner = object.__new__(DefaultRunner)
    task.config["user-id-source"] = "legacy-session"
    if invalid == "event":
        task.event.event_type = "message.received"
    elif invalid == "trigger":
        task.trigger.source = "webui"
    elif invalid == "actor":
        task.actor.actor_type = "user"
    elif invalid == "attempt":
        task.event.event_id = "schedule:other"
    elif invalid == "author":
        task.event.data["instruction_author"] = "system"
    else:
        task.event.data["instruction"] = "   "
    with pytest.raises(ValueError, match="invalid scheduled task"):
        runner._get_input_text(task, "fallback")
    with pytest.raises(ValueError, match="invalid scheduled task"):
        runner._get_user_tag(task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "names,granted", [("report.txt", True), ("draft.txt", True), ("", True), ("report.txt", False)]
)
async def test_private_dify_task_can_select_named_outputs_without_chat(task, monkeypatch, names, granted):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx

    task.config.update({"app-type": "chat", "publication-filenames": names})
    task.delivery.reply_target = None
    task.delivery.automatic_reply = False
    caps = task.context.available_apis
    caps.run_outputs = True
    caps.output_reply = False
    caps.output_commit = granted
    api = SimpleNamespace(
        register_run_output=AsyncMock(return_value=SimpleNamespace(id="registered")),
        commit_run_files=AsyncMock(return_value=[SimpleNamespace(id="registered")]),
        reply_files=AsyncMock(),
    )

    class Client:
        def __init__(self, **kwargs):
            pass

        async def chat_messages(self, **kwargs):
            for key, filename in [("a", "report.txt"), ("b", "private.txt")]:
                yield {
                    "event": "message_file",
                    "url": "/files/tools/" + key * 32 + ".txt",
                    "belongs_to": "assistant",
                    "filename": filename,
                    "mime_type": "text/plain",
                }
            yield {"event": "message", "answer": "done"}
            yield {"event": "message_end"}

    downloads = []

    def download(request):
        downloads.append(request.url.path)
        return httpx.Response(200, content=b"report")

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **opts: original(transport=httpx.MockTransport(download), **opts))
    monkeypatch.setattr("components.runner.default.AsyncDifyClient", Client)
    runner = DefaultRunner()
    monkeypatch.setattr(runner, "get_run_api", lambda ctx: api)
    results = [event async for event in runner.invoke(task)]
    assert results[-1].type == "run.completed", results[-1].data
    assert not any(frame.data.get("file_ids") for frame in results)
    api.reply_files.assert_not_awaited()
    if names == "report.txt" and granted:
        assert downloads == ["/files/tools/" + "a" * 32 + ".txt"]
        api.register_run_output.assert_awaited_once()
        assert api.register_run_output.await_args.args == ("report.txt", b"report")
        api.commit_run_files.assert_awaited_once_with(["registered"])
    else:
        assert not downloads
        api.register_run_output.assert_not_awaited()
        api.commit_run_files.assert_not_awaited()
