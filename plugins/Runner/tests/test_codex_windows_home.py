"""A Windows worker without USERPROFILE still finds the user's Codex home."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_codex_session_prompt import _requests, native_cli  # noqa: F401


def _windows_without_profile(monkeypatch, folder, status=0):
    def no_home():
        raise RuntimeError("Could not determine home directory.")

    def get_folder(_window, csidl, _token, _flags, buffer):
        assert csidl == 0x28
        buffer.value = folder
        return status

    monkeypatch.setattr(Path, "home", no_home)
    monkeypatch.setattr(sys, "platform", "win32")
    shell32 = SimpleNamespace(SHGetFolderPathW=get_folder)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(shell32=shell32), raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)


def test_missing_userprofile_uses_the_windows_profile_folder(monkeypatch, native_cli, tmp_path):  # noqa: F811
    _windows_without_profile(monkeypatch, str(tmp_path / "alice"))
    assert native_cli._shared_codex_home({}) == tmp_path / "alice" / ".codex"
    assert native_cli._shared_codex_home({"CODEX_HOME": str(tmp_path)}) == tmp_path


def test_unknown_windows_profile_names_the_setting(monkeypatch, native_cli):  # noqa: F811
    _windows_without_profile(monkeypatch, "", status=1)
    with pytest.raises(RuntimeError, match="CODEX_HOME"):
        native_cli._shared_codex_home({})


def test_other_systems_keep_the_original_error(monkeypatch, native_cli):  # noqa: F811
    _windows_without_profile(monkeypatch, "")
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="home directory"):
        native_cli._shared_codex_home({})


def test_a_session_runs_without_userprofile(monkeypatch, native_cli, tmp_path):  # noqa: F811
    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(Path, "home", no_home)
    monkeypatch.setattr(native_cli, "_user_home", lambda: tmp_path / "alice")
    assert "turn/start" in _requests(native_cli, tmp_path)
