"""Convert between selector strings and launcher identifiers."""


def format_session(type: str, id: str, *, allow_wildcard: bool = False) -> str:
    if type not in ("person", "group") and not (allow_wildcard and type == "*"):
        raise ValueError("Expected person or group as session type")
    if (
        not isinstance(id, str)
        or not id
        or id != id.strip()
        or ("*" in id and not allow_wildcard)
    ):
        raise ValueError("Invalid session ID")
    return f"{type}_{id}"


def parse_session(value: str, *, allow_wildcard: bool = False) -> tuple[str, str]:
    if not isinstance(value, str):
        raise ValueError("Expected a session string")
    kind, _, identifier = value.partition("_")
    format_session(kind, identifier, allow_wildcard=allow_wildcard)
    return kind, identifier
