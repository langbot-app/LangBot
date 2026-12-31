from contextlib import nullcontext

import pytest


@pytest.fixture
def statement_only_routes(monkeypatch):
    """Isolate statement-level service doubles. Real Chat locks are exercised in test_chat_routing."""
    from langbot.pkg.api.http.service import bot, pipeline

    for module in (bot, pipeline):
        monkeypatch.setattr(module, 'lock_pipeline_targets', lambda *args, **kwargs: nullcontext())
