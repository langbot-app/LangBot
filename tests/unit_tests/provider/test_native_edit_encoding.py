import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from langbot.pkg.provider.tools.loaders.native import NativeToolLoader


@pytest.mark.asyncio
@pytest.mark.parametrize('encoding', ['utf-8', 'gbk'])
async def test_edit_preserves_surrounding_bytes(tmp_path, monkeypatch, encoding):
    path = tmp_path / 'notes.txt'
    original = '中文 old'.encode(encoding)
    path.write_bytes(original)
    loader = NativeToolLoader(SimpleNamespace(logger=Mock(), box_service=None))

    async def run_script(script, query):
        script = script.replace('/workspace', tmp_path.as_posix())
        return json.loads(subprocess.check_output([sys.executable, '-c', script]))

    monkeypatch.setattr(loader, '_run_workspace_file_script', run_script)
    result = await loader._edit_workspace_via_box('/workspace/notes.txt', 'old', 'new', None)
    if encoding == 'utf-8':
        assert result['ok'] is True
        assert path.read_bytes() == '中文 new'.encode()
    else:
        assert path.read_bytes() == original
        assert result['ok'] is False
        assert 'UTF-8' in result['error']
