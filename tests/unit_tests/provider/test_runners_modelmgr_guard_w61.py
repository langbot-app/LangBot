"""High-signal guards for provider payloads and model-runtime boundaries."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from langbot.libs.dify_service_api.v1 import client as dify_client
from langbot.libs.dify_service_api.v1.errors import DifyAPIError
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.discover.engine import Component
from langbot.pkg.provider.modelmgr.modelmgr import ModelManager
from langbot.pkg.provider.modelmgr.token import TokenManager
from langbot.pkg.workspace.errors import WorkspaceInvariantError


def _context(workspace: str = "workspace-a", generation: int = 1) -> ExecutionContext:
    return ExecutionContext(
        instance_uuid="instance-a",
        workspace_uuid=workspace,
        placement_generation=generation,
    )


def test_token_manager_normalizes_deduplicates_and_rotates_with_wraparound():
    manager = TokenManager("fixture-provider", [" token-a ", "", "token-a", None, 7, "token-b"])

    assert manager.tokens == ["token-a", "token-b"]
    assert manager.get_token() == "token-a"
    manager.next_token()
    assert manager.get_token() == "token-b"
    manager.next_token()
    assert manager.get_token() == "token-a"

    empty = TokenManager("empty-provider", ["  ", None])
    empty.next_token()
    assert empty.get_token() == ""
    assert empty.using_token_index == 0


@pytest.mark.asyncio
async def test_model_manager_cache_indexes_newest_generation_per_workspace():
    manager = ModelManager(SimpleNamespace())
    older = SimpleNamespace(model_entity=SimpleNamespace(uuid="model-a"))
    newer = SimpleNamespace(model_entity=SimpleNamespace(uuid="model-a"))
    other_workspace = SimpleNamespace(model_entity=SimpleNamespace(uuid="model-a"))

    manager._cache_set(manager.llm_model_dict, manager._cache_key(_context(generation=1), "model-a"), older)
    manager._cache_set(manager.llm_model_dict, manager._cache_key(_context(generation=2), "model-a"), newer)
    manager._cache_set(
        manager.llm_model_dict,
        manager._cache_key(_context(workspace="workspace-b", generation=9), "model-a"),
        other_workspace,
    )

    assert await manager.runtime_llm_models_for_workspace("workspace-a") == {"model-a": newer}
    assert await manager.runtime_llm_models_for_workspace("workspace-b") == {"model-a": other_workspace}
    assert await manager.runtime_llm_models_for_workspace("missing") == {}


def test_model_manager_scope_and_provider_manifest_boundaries():
    expected = _context()
    same = _context()
    different = _context(workspace="workspace-b")

    ModelManager._ensure_same_scope(expected, same, resource="fixture")
    with pytest.raises(WorkspaceInvariantError, match="another Workspace execution scope"):
        ModelManager._ensure_same_scope(expected, different, resource="fixture")

    assert ModelManager._get_litellm_provider_from_manifest(None) is None
    assert ModelManager._get_litellm_provider_from_manifest(SimpleNamespace(spec={})) is None
    assert ModelManager._get_litellm_provider_from_manifest(
        SimpleNamespace(spec={"litellm_provider": "fixture-provider"})
    ) == "fixture-provider"
    assert ModelManager._get_litellm_provider_from_manifest(
        SimpleNamespace(spec=SimpleNamespace(get=lambda key: "fixture-provider" if key == "litellm_provider" else None))
    ) == "fixture-provider"


def test_model_manager_requester_lookup_filters_support_and_returns_missing_as_none():
    def component(name: str, supported: list[str]) -> Component:
        return Component(
            owner="fixture",
            manifest={
                "apiVersion": "v1",
                "kind": "LLMAPIRequester",
                "metadata": {"name": name, "label": {"en_US": name}},
                "spec": {"support_type": supported},
            },
            rel_path=f"requesters/{name}.yaml",
        )

    manager = ModelManager(SimpleNamespace())
    manager.requester_components = [component("llm-only", ["llm"]), component("embed-only", ["embedding"])]

    assert [item["name"] for item in manager.get_available_requesters_info("llm")] == ["llm-only"]
    assert [item["name"] for item in manager.get_available_requesters_info("")] == ["llm-only", "embed-only"]
    assert manager.get_available_requester_info_by_name("missing") is None
    assert manager.get_available_requester_manifest_by_name("embed-only").metadata.name == "embed-only"


def test_dify_payload_decoders_keep_done_and_non_object_events_distinct():
    assert dify_client._decode_sse_data(b"data: {\"event\": \"message\"}") == {"event": "message"}
    assert dify_client._decode_sse_data(b"data: [DONE]") is None
    assert dify_client._decode_sse_data(b"data:   ") is None

    with pytest.raises(DifyAPIError, match="not a JSON object"):
        dify_client._decode_sse_data(b"data: []")
    with pytest.raises(DifyAPIError, match="not valid JSON"):
        dify_client._decode_sse_data(b"data: {")

    assert dify_client._decode_upload_response(b'{"data": {"id": "file-1"}}') == {"id": "file-1"}
    assert dify_client._decode_upload_response(b'{"id": "file-2"}') == {"id": "file-2"}
    with pytest.raises(DifyAPIError, match="valid file id"):
        dify_client._decode_upload_response(b'{"data": {"id": ""}}')


class _ChunkedResponse:
    def __init__(self, chunks: list[bytes]):
        self.chunks = chunks

    async def aiter_bytes(self, *, chunk_size: int):
        assert chunk_size == 8192
        for chunk in self.chunks:
            yield chunk


@pytest.mark.asyncio
async def test_dify_sse_parser_handles_chunk_boundaries_and_ignores_non_data_lines():
    response = _ChunkedResponse(
        [
            b"event: message\n",
            b'data: {"answer": "hel',
            b'lo"}\r\n\n',
            b"data: [DONE]\n",
        ]
    )

    events = [event async for event in dify_client._iter_sse_json(response)]

    assert events == [{"answer": "hello"}]


@pytest.mark.asyncio
async def test_dify_response_limit_rejects_advertised_and_actual_oversize():
    request = httpx.Request("GET", "https://example.com/fixture")
    advertised = httpx.Response(200, headers={"Content-Length": "4"}, content=b"1234", request=request)
    with pytest.raises(DifyAPIError, match="3-byte limit"):
        await dify_client._read_limited_response(advertised, max_bytes=3)

    actual = httpx.Response(200, content=b"1234", request=request)
    with pytest.raises(DifyAPIError, match="3-byte limit"):
        await dify_client._read_limited_response(actual, max_bytes=3)


@pytest.mark.asyncio
async def test_dify_client_rejects_non_streaming_mode_before_transport():
    client = dify_client.AsyncDifyServiceClient("fixture-key", base_url="https://example.com/v1")
    stream = client.chat_messages({}, "fixture query", "test-user", response_mode="blocking")

    with pytest.raises(DifyAPIError, match="streaming"):
        await anext(stream)


def test_dify_local_upload_limit_is_enforced_before_open(tmp_path, monkeypatch):
    monkeypatch.setattr(dify_client, "_MAX_DIFY_UPLOAD_BYTES", 4)
    path = tmp_path / "fixture.bin"
    path.write_bytes(b"12345")

    with pytest.raises(ValueError, match="size limit"):
        dify_client._read_local_file_limited(path)
