from types import SimpleNamespace

import pytest

from langbot.pkg.api.http.service import desktop_session


@pytest.mark.asyncio
async def test_handoff_secret_expiry_and_poll_window(monkeypatch):
    clock = 10
    monkeypatch.setattr(desktop_session, 'time', SimpleNamespace(monotonic=lambda: clock))
    sessions = desktop_session.DesktopSessions()
    issued = sessions.issue_handoff('state', 'login')
    identifier, secret = issued['id'], issued['secret']
    assert sessions.poll(identifier, 'wrong') is None
    assert sessions.poll('unknown', secret) is None
    for _ in range(2):
        assert sessions.poll(identifier, secret) == {'status': 'pending'}
    with pytest.raises(BlockingIOError):
        sessions.poll(identifier, secret)
    clock += 1
    assert sessions.poll(identifier, secret) == {'status': 'pending'}
    clock += 599
    assert sessions.poll(identifier, secret) is None


@pytest.mark.asyncio
async def test_code_lifetime_and_single_use(monkeypatch):
    clock = 10
    monkeypatch.setattr(desktop_session, 'time', SimpleNamespace(monotonic=lambda: clock))
    sessions = desktop_session.DesktopSessions()
    code = sessions.issue_code('session', 'account')
    assert sessions.redeem(code) == {'token': 'session', 'user': 'account'}
    assert sessions.redeem(code) is None
    code = sessions.issue_code('session', 'account')
    clock += 60
    assert sessions.redeem(code) is None


def test_launcher_key_follows_data_root(tmp_path, monkeypatch):
    monkeypatch.setenv('LANGBOT_DATA_ROOT', str(tmp_path))
    assert desktop_session.launcher_key() == b''
    (tmp_path / 'desktop-launcher.key').write_text('short')
    assert desktop_session.launcher_key() == b''
    (tmp_path / 'desktop-launcher.key').write_text('k' * 43 + '\n')
    assert desktop_session.launcher_key() == b'k' * 43
