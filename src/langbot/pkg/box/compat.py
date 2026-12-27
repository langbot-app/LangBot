"""Check capabilities declared by the connected Box Runtime."""


def negotiated(client, feature: str, method: str) -> bool:
    """Require both an available method and a negotiated capability."""
    capabilities = getattr(client, 'capabilities', None)
    return (
        isinstance(capabilities, (set, frozenset))
        and feature in capabilities
        and callable(getattr(client, method, None))
    )
