"""``!weather`` looks up the whole city name, spaces included."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from components.commands.weather import Weather  # noqa: E402


def _run(arguments: str) -> tuple[list[str], list[str]]:
    """Return the cities looked up and the replies to ``!weather <arguments>``."""
    cities: list[str] = []

    async def lookup(city, _config):
        cities.append(city)
        return f"weather in {city}"

    command = Weather()
    command.plugin = SimpleNamespace(get_config=dict)
    command._get_qweather_text = lookup
    # LangBot splits the arguments of a command on single spaces.
    context = SimpleNamespace(crt_params=arguments.split(" ") if arguments else [])

    async def collect():
        return [reply.text async for reply in command._execute(context)]

    return cities, asyncio.run(collect())


@pytest.mark.parametrize(
    ("arguments", "city"),
    [
        ("北京", "北京"),
        ("New York", "New York"),
        ("Ho Chi Minh City", "Ho Chi Minh City"),
        ("  New  York ", "New York"),
    ],
)
def test_the_whole_name_is_looked_up(arguments, city):
    assert _run(arguments) == ([city], [f"weather in {city}"])


@pytest.mark.parametrize("arguments", ["", " "])
def test_a_missing_name_shows_the_usage(arguments):
    assert _run(arguments) == ([], ["请提供城市名称，例如: !weather 北京"])
