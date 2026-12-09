import asyncio
import datetime
from unittest.mock import AsyncMock

from langbot.pkg.cloud import quota_warning


TODAY = datetime.date(2026, 1, 2)


def test_settling_after_rollover_evicts_stale_workspaces(monkeypatch):
    yesterday = TODAY - datetime.timedelta(days=1)
    settled = {(str(index), yesterday) for index in range(50_000)}
    settled.add(('already-warned', TODAY))
    monkeypatch.setattr(quota_warning, '_settled', settled)

    quota_warning._settle('newly-warned', TODAY)

    assert settled == {('already-warned', TODAY), ('newly-warned', TODAY)}


def test_zero_limit_email_renders_exhausted_quota():
    subject, text, body = quota_warning.render_quota_warning_email(
        workspace_name='Example',
        used=1,
        limit=0,
        resets_at=datetime.datetime(2026, 1, 3),
        message_language='en_US',
        plans_url=None,
    )
    assert '100%' in subject
    assert '100%' in text
    assert '100%' in body
    assert 'Remaining: 0 messages' in text


async def test_zero_limit_skips_warning_even_after_usage(monkeypatch):
    warn = AsyncMock()
    tasks = set()
    monkeypatch.setattr(quota_warning, '_warn', warn)
    monkeypatch.setattr(quota_warning, '_tasks', tasks)
    monkeypatch.setattr(quota_warning, '_settled', set())

    quota_warning.maybe_schedule(None, 'workspace', used=1, limit=0, usage_date=TODAY)
    await asyncio.gather(*tasks)
    warn.assert_not_awaited()
