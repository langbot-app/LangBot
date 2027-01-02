import pytest

from tests.unit_tests.provider.box_files import mounted_loader
from tests.utils.box import make_query


@pytest.mark.parametrize('encoding', ['utf-8', 'gbk'])
async def test_edit_preserves_surrounding_bytes(tmp_path, encoding):
    path = tmp_path / 'notes.txt'
    original = '中文 old'.encode(encoding)
    path.write_bytes(original)
    result = await mounted_loader(tmp_path).invoke_tool(
        'edit', {'path': '/workspace/notes.txt', 'old_string': 'old', 'new_string': 'new'}, make_query()
    )
    if encoding == 'utf-8':
        assert result['ok'] is True
        assert path.read_bytes() == '中文 new'.encode()
    else:
        assert path.read_bytes() == original
        assert result['ok'] is False
        assert 'UTF-8' in result['error']
