import pytest

from langbot.libs.openclaw_weixin_api.types import FileItem, MessageItem, WeixinMessage
from langbot.pkg.platform.sources.openclaw_weixin import OpenClawWeixinMessageConverter
from langbot_plugin.api.entities.builtin.platform import message as platform_message


@pytest.mark.asyncio
async def test_openclaw_file_item_becomes_standard_file_with_bytes():
    message = WeixinMessage(
        item_list=[
            MessageItem(
                type=MessageItem.FILE,
                file_item=FileItem(file_name='report.pdf', len='13', _downloaded_bytes=b'file-bytes'),
            )
        ]
    )

    chain = await OpenClawWeixinMessageConverter.target2yiri(message)

    assert isinstance(chain[0], platform_message.File)
    assert chain[0].name == 'report.pdf'
    assert chain[0].size == 13
    assert chain[0].base64


@pytest.mark.asyncio
async def test_openclaw_file_item_without_bytes_keeps_metadata():
    message = WeixinMessage(
        item_list=[MessageItem(type=MessageItem.FILE, file_item=FileItem(file_name='empty.txt', len=None))]
    )

    chain = await OpenClawWeixinMessageConverter.target2yiri(message)

    assert isinstance(chain[0], platform_message.File)
    assert chain[0].name == 'empty.txt'
    assert chain[0].size == 0
    assert chain[0].base64 is None
