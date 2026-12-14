"""Keep the Runner compatible with SDK releases without performance spans."""

from contextlib import nullcontext

try:
    from langbot_plugin.utils.perf import record, span, start
except ImportError:

    def span(*args, **kwargs):
        return nullcontext()

    def start():
        return 0

    def record(*args, **kwargs):
        pass


__all__ = ["span", "start", "record"]
