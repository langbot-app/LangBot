from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from langbot.pkg.platform.sources.wechatpad import WeChatPadMessageConverter
from langbot_plugin.api.entities.builtin.platform import message as platform_message


@pytest.mark.asyncio
async def test_wechatpad_compound_file_becomes_standard_attachment():
    converter = object.__new__(WeChatPadMessageConverter)
    converter.bot = SimpleNamespace(
        cdn_download=lambda **_kwargs: {
            'Data': {'FileData': 'ZmlsZS1ieXRlcw==', 'TotalSize': 11}
        }
    )
    xml = ET.fromstring(
        '<msg><appmsg><type>6</type><title>report.pdf</title><md5>file-md5</md5>'
        '<appattach><aeskey>aes-key</aeskey><cdnattachurl>https://cdn.test/file</cdnattachurl></appattach>'
        '</appmsg></msg>'
    )

    chain = await converter._handler_compound_file({}, xml)

    assert isinstance(chain[0], platform_message.File)
    assert chain[0].id == 'file-md5'
    assert chain[0].name == 'report.pdf'
    assert chain[0].size == 11
    assert chain[0].base64 == 'ZmlsZS1ieXRlcw=='
