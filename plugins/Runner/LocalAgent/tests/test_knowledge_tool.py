"""Runner relies on the Host for lookup schemas and execution."""

from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.runner.resources import (
    AgentResources,
    KnowledgeBaseResource,
    ModelResource,
    ToolResource,
)

from pkg.run_assembly import AgentRunAssembler
from tests.test_runner import FakeRunnerAPIProxy, make_context


@pytest.mark.parametrize("auto,granted", [(True, False), (True, True), (False, False), (False, True)])
async def test_only_host_can_offer_lookup(auto, granted):
    bases = [
        KnowledgeBaseResource(kb_id="a", operations=["retrieve"]),
        KnowledgeBaseResource(kb_id="blocked", operations=["list"]),
    ]
    models = [ModelResource(model_id="model-primary")]
    tools = (
        [ToolResource(tool_name="knowledge", operations=["call", "detail"], parameters={"type": "object"})]
        if granted
        else []
    )
    api = FakeRunnerAPIProxy(models=models, knowledge_bases=bases, tools=tools)
    api.retrieve_knowledge.return_value = []
    api.call_tool = AsyncMock(return_value={"results": []})
    ctx = make_context(
        config={
            "knowledge-bases": ["a", "blocked"],
            "model": {"primary": "model-primary"},
            "box-enabled": False,
            "knowledge-auto-retrieve": auto,
            "knowledge-tool-enabled": not granted,
        },
        resources=AgentResources(models=models, knowledge_bases=bases, tools=tools),
    )
    loop = await AgentRunAssembler(api, ctx).assemble()
    assert "knowledge" not in loop.tool_executor.local_tools
    assert [t.name for t in loop.tools].count("knowledge") == int(granted)
    api.retrieve_knowledge.assert_not_awaited()
    await loop.hooks.render_request(await loop.hooks.prepare_model_turn(loop.messages))
    assert [c.kwargs["kb_id"] for c in api.retrieve_knowledge.await_args_list] == ["a"] * int(auto)
