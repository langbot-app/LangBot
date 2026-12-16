"""Optional Host-side history search for run-scoped model grants."""

from unittest.mock import AsyncMock

import pytest

from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message
from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIException
from langbot_plugin.api.proxies.runner import PermissionDeniedError, RunnerAPIProxy
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from tests.api.proxies.test_langbot_api import FakeHandler
from tests.api.test_runner_public_apis import context

pytestmark = pytest.mark.asyncio
HISTORY = [
    Message(role="assistant", content="a"),
    Message(role="tool", content="b", tool_call_id="call"),
    Message(role="user", content="c"),
]


def runner(response, *, legacy=False):
    features = ["llm.reasoning_level"]
    if not legacy:
        features.append("llm.history_budget")
    handler = FakeHandler(
        {
            Action.GET_LANGBOT_VERSION: {"api_features": features},
            Action.COUNT_TOKENS: response,
        }
    )
    ctx = context()
    ctx.resources.models[0].operations.append("count_tokens")
    return RunnerAPIProxy(ctx, handler), handler


@pytest.mark.parametrize("start, tokens", [(0, 4), (2, 0), (3, None)])
async def test_history_budget_round_trip(start, tokens):
    api, handler = runner({"history_start": start, "tokens": tokens})
    handler.call_action = AsyncMock(wraps=handler.call_action)
    result = await api.find_history_suffix(
        "one", HISTORY, max_tokens=4, reasoning_level="low", timeout=7
    )
    assert result == (start, tokens)
    assert handler.calls == [
        (Action.GET_LANGBOT_VERSION, {}, 7),
        (
            Action.COUNT_TOKENS,
            {
                "run_id": "one",
                "llm_model_uuid": "one",
                "messages": [m.model_dump() for m in HISTORY],
                "funcs": [],
                "extra_args": {},
                "history_budget": 4,
                "reasoning_level": "low",
                "timeout": 7,
            },
            7,
        ),
    ]
    assert handler.call_action.call_args.kwargs["cancel_peer_on_cancel"] is True


async def test_legacy_host_and_unsupported_history_use_client_search():
    api, handler = runner({}, legacy=True)
    assert await api.find_history_suffix("one", HISTORY, max_tokens=5) is None
    assert [a for a, _, _ in handler.calls] == [Action.GET_LANGBOT_VERSION]
    api, handler = runner({"history_start": 0, "tokens": 4})
    image = ContentElement.from_image_url("https://example.com/a")
    media = [Message(role="user", content=[ContentElement.from_text("a"), image])]
    assert await api.find_history_suffix("one", media, max_tokens=5) is None
    long = [HISTORY[0]] * 1025
    assert await api.find_history_suffix("one", long, max_tokens=5) is None
    assert not handler.calls
    assert await api.find_history_suffix("one", long[:-1], max_tokens=5) == (0, 4)


async def test_history_preflight_runs_before_feature_lookup():
    api, handler = runner({})
    with pytest.raises(PermissionDeniedError):
        await RunnerAPIProxy(context(), handler).find_history_suffix(
            "one", HISTORY, max_tokens=4
        )
    for limit in (True, -1, 2.5):
        with pytest.raises(ValueError):
            await api.find_history_suffix("one", HISTORY, max_tokens=limit)
    api.ctx.runtime.deadline_at = 1
    with pytest.raises(AgentAPIException) as error:
        await api.find_history_suffix("one", HISTORY, max_tokens=4)
    assert error.value.error.code == "deadline_exceeded"
    assert not handler.calls


@pytest.mark.parametrize(
    "response",
    [
        {"tokens": 3},
        {"history_start": 3},
        {"history_start": False, "tokens": 3},
        {"history_start": -1, "tokens": 3},
        {"history_start": 4, "tokens": None},
        {"history_start": 1, "tokens": 3},
        {"history_start": 2, "tokens": True},
        {"history_start": 2, "tokens": -1},
        {"history_start": 2, "tokens": 5},
        {"history_start": 2, "tokens": None},
        {"history_start": 3, "tokens": 1},
    ],
)
async def test_bad_history_result_is_not_treated_as_a_legacy_host(response):
    api, handler = runner(response)
    with pytest.raises((AgentAPIException, ValueError)):
        await api.find_history_suffix("one", HISTORY, max_tokens=4)
    assert len(handler.calls) == 2
