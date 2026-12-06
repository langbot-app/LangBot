"""Installation-level plugin APIs must keep working inside a Runner run."""

import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
from langbot_plugin.api.proxies.invocation import bind_invocation
from langbot_plugin.api.proxies.langbot_api import LangBotAPIProxy
from langbot_plugin.api.proxies.runner import RunnerAPIProxy
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from tests.api.proxies.test_agent_run_api_proxy import create_mock_context


# (method, args, kwargs, expected action, expected payload, host response, result)
CASES = [
    (
        "get_bots",
        (),
        {},
        Action.GET_BOTS,
        {},
        {"bots": [{"uuid": "b"}]},
        [{"uuid": "b"}],
    ),
    (
        "get_bot_info",
        ("b",),
        {},
        Action.GET_BOT_INFO,
        {"bot_uuid": "b"},
        {"bot": {"uuid": "b"}},
        {"uuid": "b"},
    ),
    (
        "get_config_file",
        ("key",),
        {},
        Action.GET_CONFIG_FILE,
        {"file_key": "key"},
        {"file_base64": "aGk="},
        b"hi",
    ),
    (
        "list_plugins_manifest",
        (),
        {},
        Action.LIST_PLUGINS_MANIFEST,
        {},
        {"plugins": ["p"]},
        ["p"],
    ),
    ("list_commands", (), {}, Action.LIST_COMMANDS, {}, {"commands": ["c"]}, ["c"]),
    (
        "vector_upsert",
        ("kb", [[0.1]], ["id"]),
        {"documents": ["doc"]},
        Action.VECTOR_UPSERT,
        {
            "collection_id": "kb",
            "vectors": [[0.1]],
            "ids": ["id"],
            "metadata": None,
            "documents": ["doc"],
        },
        {},
        None,
    ),
    (
        "vector_search",
        ("kb", [0.1]),
        {"top_k": 3, "search_type": "hybrid", "query_text": "q", "vector_weight": 0.7},
        Action.VECTOR_SEARCH,
        None,
        {"results": [{"id": "id"}]},
        [{"id": "id"}],
    ),
    (
        "vector_delete",
        ("kb",),
        {"file_ids": ["f"]},
        Action.VECTOR_DELETE,
        None,
        {"count": 2},
        2,
    ),
    (
        "vector_list",
        ("kb",),
        {"limit": 5},
        Action.VECTOR_LIST,
        None,
        {"items": [], "total": 0},
        {"items": [], "total": 0},
    ),
    (
        "get_knowledge_file_stream",
        ("files/a.pdf",),
        {},
        Action.GET_KNOWLEDEGE_FILE_STREAM,
        {"storage_path": "files/a.pdf"},
        {"file_key": "local-key"},
        b"hi",
    ),
    (
        "list_parsers",
        (),
        {"mime_type": "application/pdf"},
        Action.LIST_PARSERS,
        None,
        {"parsers": [{"plugin_name": "P"}]},
        [{"plugin_name": "P"}],
    ),
    (
        "invoke_parser",
        ("a", "P", "files/a.pdf", "application/pdf", "a.pdf"),
        {},
        Action.INVOKE_PARSER,
        None,
        {"text": "t", "sections": [], "metadata": {}},
        {"text": "t", "sections": [], "metadata": {}},
    ),
]


def _handler(response):
    handler = MagicMock()
    handler.call_action = AsyncMock(return_value=response)
    # Knowledge files arrive as a FILE_CHUNK transfer read from local storage.
    handler.read_local_file = AsyncMock(return_value=b"hi")
    handler.delete_local_file = AsyncMock()
    return handler


def _plain_call(name, args, kwargs, response):
    """Record what the same call sends outside any run."""
    handler = _handler(response)
    return handler, getattr(LangBotAPIProxy(handler), name)(*args, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "args", "kwargs", "action", "payload", "response", "expected"),
    CASES,
    ids=[case[0] for case in CASES],
)
async def test_installation_api_inside_run_matches_plain_plugin_call(
    name, args, kwargs, action, payload, response, expected
):
    plain_handler, plain_call = _plain_call(name, args, kwargs, response)
    assert await plain_call == expected
    plain_payload = plain_handler.call_action.await_args.args[1]

    ctx = create_mock_context()
    handler = _handler(response)
    run_api = RunnerAPIProxy(ctx=ctx, plugin_runtime_handler=handler)
    with bind_invocation(handler, run_api):
        # Through the shared plugin API (the reported AttributeError path).
        assert (
            await getattr(LangBotAPIProxy(handler), name)(*args, **kwargs) == expected
        )
        # And directly on ctx.api.
        assert await getattr(run_api, name)(*args, **kwargs) == expected

    for call in handler.call_action.await_args_list:
        assert call.args[0] == action
        # Installation-level actions carry no run_id; the wire payload is the
        # same as outside a run.
        assert call.args[1] == plain_payload
        if payload is not None:
            assert call.args[1] == payload


def test_every_run_scoped_plugin_method_exists_on_runner_api():
    """A run-scoped method missing on RunnerAPIProxy raises AttributeError in runs."""
    missing = []
    for name, value in vars(LangBotAPIProxy).items():
        if not callable(value) or not hasattr(value, "__wrapped__"):
            continue
        runner_method = getattr(RunnerAPIProxy, name, None)
        if runner_method is None:
            missing.append(name)
            continue
        plain = inspect.signature(value.__wrapped__).parameters
        runner = inspect.signature(runner_method).parameters
        # call_tool deliberately drops session/query_id inside a run.
        dropped = {"session", "query_id"} if name == "call_tool" else set()
        assert set(plain) - dropped <= set(runner), name
    assert missing == []


@pytest.mark.asyncio
async def test_send_message_timeout_is_accepted_inside_run():
    ctx = create_mock_context()
    handler = MagicMock()
    handler.call_action = AsyncMock(return_value={"result": {"ok": True}})
    run_api = RunnerAPIProxy(ctx=ctx, plugin_runtime_handler=handler)
    chain = MessageChain([Plain(text="hi")])
    with bind_invocation(handler, run_api):
        await LangBotAPIProxy(handler).send_message(
            "b", "group", "g", chain, timeout=42
        )
    action, data, timeout = handler.call_action.await_args.args[:3]
    assert action == Action.CALL_PLATFORM_API
    assert data["run_id"] == ctx.run_id
    assert data["action"] == "send_message"
    assert timeout == 42

    with pytest.raises(ValueError):
        await run_api.send_message("b", "group", "g", chain, timeout=0)

    await run_api.send_message("b", "group", "g", chain)
    assert handler.call_action.await_args.args[2] == 180.0
