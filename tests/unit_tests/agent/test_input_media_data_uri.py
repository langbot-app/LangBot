from types import SimpleNamespace

import pytest

from langbot.pkg.agent.runner.input_media import read_component_bytes
from langbot_plugin.api.entities.builtin.platform import message as platform_message


@pytest.mark.asyncio
async def test_id_only_file_can_read_a_secure_data_uri_from_adapter():
    async def get_file_url(_file_id):
        return _data_uri()

    adapter = SimpleNamespace(get_file_url=get_file_url)
    component = platform_message.File(id='media-1', name='report.pdf')

    result = await read_component_bytes(component, adapter=adapter)

    assert result == (b'file-bytes', 'application/pdf')


def _data_uri() -> str:
    return 'data:application/pdf;base64,ZmlsZS1ieXRlcw=='
