"""Native runtime process cleanup and session serialization."""

import asyncio
import os

import pytest
from langbot_plugin.api.agent_tools import runtime_support as support


def test_workspace_defaults_and_invalid_shared_path(tmp_path, monkeypatch):
    monkeypatch.delenv("LANGBOT_PLUGIN_RUNTIME_PROFILE", raising=False)
    assert support.local_workspace() == os.getcwd()
    monkeypatch.setenv("LANGBOT_PLUGIN_RUNTIME_PROFILE", "shared")
    monkeypatch.setattr(support, "SHARED_DATA_ROOT", tmp_path)
    expected = tmp_path / "workspace"
    assert support.local_workspace() == str(expected)
    assert expected.is_dir()
    assert support.local_workspace(str(tmp_path)) == str(tmp_path)
    with pytest.raises(ValueError, match="writable"):
        support.local_workspace(str(tmp_path / "missing"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX session locking")
@pytest.mark.asyncio
async def test_same_session_serialized_distinct_accounts_independent(tmp_path):
    entered = []
    release = asyncio.Event()

    async def first():
        async with support.session_guard(str(tmp_path / "account-A"), "session-1"):
            entered.append("first")
            await release.wait()

    async def second(home):
        async with support.session_guard(str(home), "session-1"):
            entered.append(str(home.name))

    a = asyncio.create_task(first())
    await asyncio.sleep(0)
    b = asyncio.create_task(second(tmp_path / "account-A"))
    c = asyncio.create_task(second(tmp_path / "account-B"))
    await asyncio.sleep(0.1)
    try:
        assert entered == ["first", "account-B"]
        release.set()
        await asyncio.gather(a, b, c)
        assert entered[-1] == "account-A"
    finally:
        release.set()
        await asyncio.gather(a, b, c, return_exceptions=True)


@pytest.mark.asyncio
async def test_cleanup_os_failure_never_becomes_successful_ack(monkeypatch):
    async def failure(process):
        raise PermissionError("fixture kill denied")

    monkeypatch.setattr(support, "_terminate", failure)
    with pytest.raises(support.ProcessCleanupUnconfirmed):
        await support.terminate_process_group(object())
