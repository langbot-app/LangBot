from __future__ import annotations

import asyncio
import os
import base64
import time
import re
import uuid

from PIL import Image

from ....render.text_image import TextImageRenderer, _TextToImageCapacityError, _MAX_TEXT_TO_IMAGE_CHARS

from .. import strategy as strategy_model
from .forward import ForwardComponentStrategy
import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query
import langbot_plugin.api.entities.builtin.platform.message as platform_message


_MAX_RENDERED_IMAGE_BYTES = 10 * 1024 * 1024
_DIGIT_PATTERN = re.compile(r'\d+')


@strategy_model.strategy_class('image')
class Text2ImageStrategy(strategy_model.LongTextStrategy, TextImageRenderer):
    async def initialize(self):
        pass

    async def process(self, message: str, query: pipeline_query.Query) -> list[platform_message.MessageComponent]:
        if len(message) > _MAX_TEXT_TO_IMAGE_CHARS:
            self.ap.logger.warning(
                f'Text-to-image input exceeds {_MAX_TEXT_TO_IMAGE_CHARS} characters; using forward message'
            )
            return await ForwardComponentStrategy(self.ap).process(message, query)

        def render() -> str:
            render_id = f'{int(time.time())}-{uuid.uuid4().hex}'
            img_path = f'temp/{render_id}.png'
            compressed_path = f'temp/{render_id}-compressed.png'
            try:
                self.text_to_image(
                    text_str=message,
                    save_as=img_path,
                    query=query,
                )
                compressed_path, _ = self.compress_image(
                    img_path,
                    outfile=compressed_path,
                )
                with open(compressed_path, 'rb') as f:
                    image_bytes = f.read(_MAX_RENDERED_IMAGE_BYTES + 1)
                if len(image_bytes) > _MAX_RENDERED_IMAGE_BYTES:
                    raise _TextToImageCapacityError(
                        f'Rendered image exceeds the {_MAX_RENDERED_IMAGE_BYTES}-byte limit'
                    )
                return base64.b64encode(image_bytes).decode('utf-8')
            finally:
                for path in {img_path, compressed_path}:
                    if os.path.exists(path):
                        os.remove(path)

        # Font measurement, image rendering and compression are CPU-bound PIL
        # work and must not block the shared asyncio loop for every tenant.
        try:
            image_base64 = await asyncio.to_thread(render)
        except _TextToImageCapacityError as exc:
            self.ap.logger.warning(f'{exc}; using forward message')
            return await ForwardComponentStrategy(self.ap).process(message, query)

        return [
            platform_message.Image(
                base64=image_base64,
            )
        ]

    def indexNumber(self, path=''):
        """
        查找字符串中数字所在串中的位置
        :param path:目标字符串
        :return:<class 'list'>: <class 'list'>: [['1', 16], ['2', 35], ['1', 51]]
        """
        return [[match.group(0), match.start()] for match in _DIGIT_PATTERN.finditer(path)]

    def get_size(self, file):
        # 获取文件大小:KB
        size = os.path.getsize(file)
        return size / 1024

    def get_outfile(self, infile, outfile):
        if outfile:
            return outfile
        dir, suffix = os.path.splitext(infile)
        outfile = '{}-out{}'.format(dir, suffix)
        return outfile

    def compress_image(self, infile, outfile='', kb=100, step=20, quality=90):
        """不改变图片尺寸压缩到指定大小
        :param infile: 压缩源文件
        :param outfile: 压缩文件保存地址
        :param mb: 压缩目标,KB
        :param step: 每次调整的压缩比率
        :param quality: 初始压缩比率
        :return: 压缩文件地址，压缩文件大小
        """
        o_size = self.get_size(infile)
        if o_size <= kb:
            return infile, o_size
        outfile = self.get_outfile(infile, outfile)
        while o_size > kb:
            with Image.open(infile) as im:
                im.save(outfile, quality=quality)
            if step <= 0 or quality - step < 0:
                break
            quality -= step
            o_size = self.get_size(outfile)
        return outfile, self.get_size(outfile)
