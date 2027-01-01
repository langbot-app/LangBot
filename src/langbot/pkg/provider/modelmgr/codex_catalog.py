"""Codex model metadata shared by temporary scan requesters and live requesters."""

from collections import OrderedDict


def _cache(ap) -> OrderedDict:
    cache = getattr(ap, '_codex_reasoning_catalogs', None)
    if not isinstance(cache, OrderedDict):
        cache = OrderedDict()
        ap._codex_reasoning_catalogs = cache
    return cache


def reasoning_catalog(ap, workspace: str, provider: str) -> dict[str, tuple[str, ...]]:
    cache = _cache(ap)
    key = workspace, provider
    result = cache.setdefault(key, {})
    cache.move_to_end(key)
    if len(cache) > 256:
        cache.popitem(last=False)
    return result


def invalidate_catalog(ap, workspace: str, provider: str) -> None:
    # Detach in-flight scans as well as any metadata from a previous sign-in.
    _cache(ap).pop((workspace, provider), None)
