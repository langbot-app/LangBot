"""A malformed third-party tool manifest must not break the whole tool catalog.

Regression for Cloud errors seen 2026-12-06: a plugin tool without ``spec.llm_prompt``
raised ``KeyError: 'llm_prompt'`` and a tool whose ``spec.parameters`` was a list raised
``ValidationError ... LLMTool parameters``; both aborted ``PreProcessor`` for every
query of the pipeline, so the bot stopped replying entirely.
"""

from __future__ import annotations

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.provider.tools.loaders.plugin import PluginToolLoader


def _tool(name: str, spec, owner: str = 'author/plugin'):
    return SimpleNamespace(
        owner=owner,
        metadata=SimpleNamespace(name=name, description=SimpleNamespace(en_US=f'{name} desc')),
        spec=spec,
    )


GOOD = _tool('good_tool', {'llm_prompt': 'Good', 'parameters': {'type': 'object', 'properties': {}}})
NO_PROMPT = _tool('no_prompt', {'parameters': {'type': 'object', 'properties': {}}})
LIST_PARAMS = _tool(
    'list_params',
    {'llm_prompt': 'Bad', 'parameters': [{'name': 'action', 'type': 'string'}]},
)


def _loader(tools):
    logger = Mock()
    connector = SimpleNamespace(list_tools=AsyncMock(return_value=tools))
    return PluginToolLoader(SimpleNamespace(plugin_connector=connector, logger=logger)), logger


@pytest.mark.asyncio
async def test_catalog_skips_malformed_tools_and_keeps_valid_ones():
    loader, logger = _loader([NO_PROMPT, GOOD, LIST_PARAMS])

    catalog = await loader.get_tool_catalog(['author/plugin'])

    assert [item['name'] for item in catalog] == ['good_tool']
    assert catalog[0]['description'] == 'Good'
    assert catalog[0]['parameters'] == {'type': 'object', 'properties': {}}

    # The surviving catalog must materialize into LLM tools (the step that raised
    # pydantic ValidationError in production).
    toolmgr = import_module('langbot.pkg.provider.tools.toolmgr')
    tools = toolmgr.ToolManager.tools_from_catalog(catalog)
    assert [tool.name for tool in tools] == ['good_tool']

    warned = ' '.join(str(call.args) for call in logger.warning.call_args_list)
    assert 'no_prompt' in warned and 'llm_prompt' in warned
    assert 'list_params' in warned and 'got list' in warned


@pytest.mark.asyncio
async def test_get_tools_skips_malformed_tools():
    loader, _ = _loader([LIST_PARAMS, GOOD, NO_PROMPT])

    tools = await loader.get_tools()

    assert [tool.name for tool in tools] == ['good_tool']
    assert await loader.get_tool('list_params') is None


@pytest.mark.asyncio
async def test_malformed_tool_is_reported_once_per_process():
    loader, logger = _loader([NO_PROMPT])

    for _ in range(3):
        assert await loader.get_tool_catalog() == []

    assert logger.warning.call_count == 1


@pytest.mark.asyncio
async def test_missing_human_description_falls_back_to_name():
    tool = SimpleNamespace(
        owner='author/plugin',
        metadata=SimpleNamespace(name='plain', description=None),
        spec={'llm_prompt': 'Plain', 'parameters': {'type': 'object'}},
    )
    loader, _ = _loader([tool])

    catalog = await loader.get_tool_catalog()

    assert catalog[0]['human_desc'] == 'plain'
