"""Non-positive message-count config values must fall back to manifest defaults.

``manifest.yaml`` declares ``max_messages``, ``default_summary_count`` and
``auto_summary_threshold`` as plain ``int`` fields with defaults but no ``min``,
and Core's plugin-config coercion checks types only, so the plugin guards its
own reads. A configured ``0`` used to reach real code paths: the
``[-max_messages:]`` trim slice kept the whole buffer forever (``[-0:]`` is the
full list), ``current_count - watermark >= threshold`` fired an LLM summary on
every recorded message, and ``get_recent_messages()`` returned everything
instead of the recent N.

Pre-fix failure (assertions marked ``PRE-FIX`` below): each getter returned the
configured non-positive value instead of the manifest default (500 / 100 / 200),
and one recorded message with ``auto_summary_threshold: 0`` spawned an
auto-summary task.

The harness (``FakeHost`` + ``bind_invocation``) is shared with
``test_installation_scoped_state.py`` in this directory.
"""

from __future__ import annotations

import asyncio

import pytest
from langbot_plugin.api.proxies.invocation import bind_invocation

from test_installation_scoped_state import CONFIG_A, FakeHost, _binding, _plugin, _record

# (config key, getter, manifest default) for every message-count setting.
_COUNT_SETTINGS = [
    ("max_messages", "_get_max_messages", 500),
    ("default_summary_count", "_get_default_summary_count", 100),
    ("auto_summary_threshold", "_get_auto_summary_threshold", 200),
]

# A non-positive count is just as invalid as an unparseable one.
NON_POSITIVE_VALUES = [0, -1, 0.0, "0", "-200"]

# Positive values must survive every spelling the WebUI could persist.
POSITIVE_VALUES = [(3, 3), (500, 500), ("250", 250), (3.0, 3)]

# ``_as_int`` already rejects these; positive-int coercion must not change that.
UNPARSEABLE_VALUES = [True, "abc", None]


def _resolved_count(setting: str, getter: str, raw_value) -> int:
    """Resolve one configured value through the plugin's real config path."""

    host = FakeHost()
    plugin = _plugin(host)
    config = {**CONFIG_A, setting: raw_value}
    with bind_invocation(host, config=config, binding=_binding("installation-a")):
        return getattr(plugin, getter)()


def test_non_positive_config_values_fall_back_to_defaults():
    """A zeroed config must not reach record_message's trim or trigger logic."""

    async def scenario():
        host = FakeHost()
        plugin = _plugin(host)
        binding = _binding("installation-a")
        zeroed = {
            **CONFIG_A,
            "max_messages": 0,
            "default_summary_count": 0,
            "auto_summary_threshold": 0,
        }

        with bind_invocation(host, config=zeroed, binding=binding):
            await _record(plugin, "group-1", "hello")
            # PRE-FIX: every getter returned the configured 0, so the buffer was
            # trimmed with a [-0:] slice (never shrinks) and the threshold
            # comparison held on every message.
            assert plugin._get_max_messages() == 500
            assert plugin._get_default_summary_count() == 100
            assert plugin._get_auto_summary_threshold() == 200
            assert plugin.get_message_count("group", "group-1") == 1
        assert plugin._tasks == {}

    asyncio.run(scenario())


def test_zero_threshold_does_not_fire_a_summary_per_message():
    """``auto_summary_threshold: 0`` must not summarize every inbound message."""

    async def scenario():
        host = FakeHost()
        plugin = _plugin(host)
        binding = _binding("installation-a")
        hold = asyncio.Event()

        async def fake_generate_summary(**kwargs):
            await hold.wait()
            return "summary"

        plugin.generate_summary = fake_generate_summary  # type: ignore[assignment]
        config = {**CONFIG_A, "auto_summary_enabled": True, "auto_summary_threshold": 0}

        with bind_invocation(host, config=config, binding=binding):
            await _record(plugin, "group-1", "hello", bot_uuid="bot-1")
            # PRE-FIX: threshold 0 satisfied the watermark comparison on the
            # first message and an auto-summary task was spawned for it.
            assert plugin._tasks == {}

    asyncio.run(scenario())


@pytest.mark.parametrize(("setting", "getter", "default"), _COUNT_SETTINGS)
def test_non_positive_values_resolve_to_the_manifest_default(setting, getter, default):
    for raw_value in NON_POSITIVE_VALUES:
        assert _resolved_count(setting, getter, raw_value) == default, (setting, raw_value)


@pytest.mark.parametrize(("setting", "getter", "default"), _COUNT_SETTINGS)
def test_positive_values_pass_through_unchanged(setting, getter, default):
    for raw_value, expected in POSITIVE_VALUES:
        assert _resolved_count(setting, getter, raw_value) == expected, (setting, raw_value)


@pytest.mark.parametrize(("setting", "getter", "default"), _COUNT_SETTINGS)
def test_unparseable_values_still_fall_back_to_the_default(setting, getter, default):
    for raw_value in UNPARSEABLE_VALUES:
        assert _resolved_count(setting, getter, raw_value) == default, (setting, raw_value)
