import pytest

from langbot_plugin.utils.session import format_session, parse_session


@pytest.mark.parametrize("value", ["group_a_b", "person_123", "group_*", "*_123"])
def test_session_round_trip(value):
    wildcard = "*" in value
    assert (
        format_session(
            *parse_session(value, allow_wildcard=wildcard), allow_wildcard=wildcard
        )
        == value
    )


@pytest.mark.parametrize(
    "value", [None, "", "group_", "person", "bot_a", "person_ x", "group_*", "*_123"]
)
def test_invalid_session(value):
    with pytest.raises(ValueError):
        parse_session(value)
