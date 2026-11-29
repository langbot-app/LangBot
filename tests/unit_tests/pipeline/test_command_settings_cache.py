from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import TypeAdapter

from langbot.pkg.api.application.execution import EXECUTION_OPERATIONS
from langbot.pkg.pipeline.process.command_settings import get_bot_command_settings
from langbot.pkg.plugin.handler import _is_host_reserved_query_var


@pytest.mark.asyncio
async def test_cached_command_settings_keep_query_vars_readable_by_plugins():
    runtime_bot = SimpleNamespace(bot_entity=SimpleNamespace(command_settings={'enabled': True, 'prefixes': ['!']}))
    lookup = AsyncMock(return_value=runtime_bot)
    ap = SimpleNamespace(platform_mgr=SimpleNamespace(get_bot_by_uuid=lookup), logger=Mock())
    query = SimpleNamespace(bot_uuid='bot', variables={})

    assert await get_bot_command_settings(ap, query) == (True, ['!'])
    assert await get_bot_command_settings(ap, query) == (True, ['!'])
    lookup.assert_awaited_once()

    output_type = next(item.output_type for item in EXECUTION_OPERATIONS if item.action == 'get_query_vars')
    TypeAdapter(output_type).validate_python({'vars': query.variables}, strict=True)


def test_plugins_cannot_overwrite_cached_command_settings():
    assert _is_host_reserved_query_var('_bot_command_settings')
