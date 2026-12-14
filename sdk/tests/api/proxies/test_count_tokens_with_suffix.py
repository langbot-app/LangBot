"""Runner token budgeting across Host versions."""

from unittest.mock import AsyncMock

import pytest

from langbot_plugin.api.definition.plugin import NonePlugin
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.api.entities.builtin.resource.tool import LLMTool
from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIException
from langbot_plugin.api.proxies.runner import PermissionDeniedError, RunnerAPIProxy
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from tests.api.proxies.test_langbot_api import FakeHandler
from tests.api.test_runner_public_apis import context

pytestmark = pytest.mark.asyncio
MESSAGES = [Message(role="assistant", content="a"), Message(role="user", content="b")]
TOOL = LLMTool(name="test", human_desc="", description="", parameters={}, func=print)


def runner(response, *, legacy=False):
    features = ["llm.reasoning_level"]
    if not legacy:
        features.append("llm.count_tokens_with_suffix")
    handler = FakeHandler(
        {
            Action.GET_LANGBOT_VERSION: {"api_features": features},
            Action.COUNT_TOKENS: response,
        }
    )
    ctx = context()
    ctx.resources.models[0].operations.append("count_tokens")
    return RunnerAPIProxy(ctx, handler), handler


async def test_plugin_with_late_runtime_binding_can_negotiate_reasoning():
    # BasePlugin does not call LangBotAPIProxy.__init__.
    plugin = NonePlugin()
    _, handler = runner({})
    plugin.plugin_runtime_handler = handler
    assert await plugin._reasoning_payload("low") == {"reasoning_level": "low"}


@pytest.mark.parametrize("limit, full", [(4, 25), (3, None)])
@pytest.mark.parametrize("legacy", [True, False])
async def test_budget_preserves_scope_tools_and_reasoning(limit, full, legacy):
    def respond(data):
        if legacy:
            assert "suffix" not in data
            return {"tokens": 4 if len(data["messages"]) == 1 else 25}
        return {"suffix_tokens": 4, "tokens": full}

    api, handler = runner(respond, legacy=legacy)
    handler.call_action = AsyncMock(wraps=handler.call_action)
    counts = await api.count_tokens_with_suffix(
        "one",
        MESSAGES,
        [TOOL],
        {"temperature": 0.2},
        10,
        suffix_start=1,
        max_suffix_tokens=limit,
        reasoning_level="low",
    )
    assert counts == (4, full)
    assert handler.calls[0][0] == Action.GET_LANGBOT_VERSION
    assert handler.calls[0][2] == 10
    calls = handler.calls[1:]
    assert len(calls) == (2 if legacy and full is not None else 1)
    for call in handler.call_action.await_args_list[1:]:
        assert call.kwargs["cancel_peer_on_cancel"] is (not legacy)
    for index, (action, data, timeout) in enumerate(calls):
        assert action == Action.COUNT_TOKENS
        tail_only = legacy and index == 0
        messages = MESSAGES[1:] if tail_only else MESSAGES
        assert data["messages"] == [m.model_dump() for m in messages]
        assert data["funcs"] == ([] if tail_only else [TOOL.model_dump()])
        assert data["run_id"] == data["llm_model_uuid"] == "one"
        assert data["extra_args"] == {"temperature": 0.2}
        assert data["reasoning_level"] == "low"
        assert data["timeout"] == timeout == 10
        if not legacy:
            assert data["suffix"] == {"start": 1, "max_tokens": limit}


async def test_expired_run_cannot_start_feature_lookup():
    api, handler = runner({})
    api.ctx.runtime.deadline_at = 1
    with pytest.raises(AgentAPIException) as error:
        await api.count_tokens_with_suffix(
            "one", MESSAGES, suffix_start=1, max_suffix_tokens=10
        )
    assert error.value.error.code == "deadline_exceeded"
    assert not handler.calls


async def test_grants_checked_before_arguments_or_feature_lookup():
    handler = FakeHandler()
    api = RunnerAPIProxy(context(), handler)
    with pytest.raises(PermissionDeniedError):
        await api.count_tokens_with_suffix(
            "one", MESSAGES, suffix_start=-1, max_suffix_tokens=1
        )
    assert not handler.calls


@pytest.mark.parametrize(
    "start, limit", [(-1, 0), (3, 0), (False, 0), (0, True), (0, -1), (0, 1.5)]
)
async def test_invalid_bounds_are_local_errors(start, limit):
    api, handler = runner({})
    with pytest.raises(ValueError):
        await api.count_tokens_with_suffix(
            "one", MESSAGES, suffix_start=start, max_suffix_tokens=limit
        )
    assert not handler.calls


@pytest.mark.parametrize(
    "response",
    [
        {"tokens": 23},
        {"suffix_tokens": 5},
        {"suffix_tokens": True, "tokens": 23},
        {"suffix_tokens": -1, "tokens": 23},
        {"suffix_tokens": 4, "tokens": False},
        {"suffix_tokens": 4, "tokens": -1},
        {"suffix_tokens": 4, "tokens": None},
        {"suffix_tokens": 5, "tokens": 23},
    ],
)
async def test_malformed_count_is_not_retried_as_legacy(response):
    api, handler = runner(response)
    with pytest.raises((AgentAPIException, ValueError)):
        await api.count_tokens_with_suffix(
            "one", MESSAGES, suffix_start=1, max_suffix_tokens=4
        )
    assert [a for a, _, _ in handler.calls] == [
        Action.GET_LANGBOT_VERSION,
        Action.COUNT_TOKENS,
    ]
