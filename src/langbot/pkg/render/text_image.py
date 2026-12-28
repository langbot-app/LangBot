from __future__ import annotations

import bisect
import functools

from PIL import Image, ImageDraw, ImageFont

_MAX_TEXT_TO_IMAGE_CHARS = 100000
_MAX_TEXT_TO_IMAGE_LINES = 256
_MAX_TEXT_TO_IMAGE_PIXELS = 8_000_000


class _TextToImageCapacityError(ValueError):
    """The requested image would exceed a deterministic resource boundary."""


class TextImageRenderer:
    def __init__(self, ap):
        self.ap = ap

    @functools.lru_cache(maxsize=16)
    def get_font(self, font_path: str):
        return ImageFont.truetype(
            font_path,
            32,
            encoding='utf-8',
        )

    @staticmethod
    def _fitting_length(text: str, text_width: int, font) -> int:
        """How many leading characters fit in ``text_width``, at least one.

        Characters differ in width, so the prefix itself is measured. It grows
        from one character, which keeps the cost independent of the text left.
        """

        high = 1
        while high < len(text) and font.getlength(text[:high]) <= text_width:
            high = min(high * 2, len(text))
        lengths = range(1, high + 1)
        return max(1, bisect.bisect_right(lengths, text_width, key=lambda length: font.getlength(text[:length])))

    def _split_text_lines(self, text_str: str, text_width: int, font) -> list[str]:
        """Split text while guaranteeing that every loop iteration advances."""

        if len(text_str) > _MAX_TEXT_TO_IMAGE_CHARS:
            raise _TextToImageCapacityError(f'Text-to-image input exceeds {_MAX_TEXT_TO_IMAGE_CHARS} characters')

        final_lines: list[str] = []

        def append_line(value: str) -> None:
            if len(final_lines) >= _MAX_TEXT_TO_IMAGE_LINES:
                raise _TextToImageCapacityError(f'Text-to-image output exceeds {_MAX_TEXT_TO_IMAGE_LINES} lines')
            final_lines.append(value)

        text_width = max(int(text_width), 1)
        for line in text_str.replace('\t', '    ').split('\n'):
            line_width = font.getlength(line)
            if not line or line_width < text_width:
                append_line(line)
                continue

            rest_text = line
            while rest_text:
                point = self._fitting_length(rest_text, text_width, font)

                if 0 < point < len(rest_text) and rest_text[point - 1].isdigit() and rest_text[point].isdigit():
                    number_start = point - 1
                    while number_start > 0 and rest_text[number_start - 1].isdigit():
                        number_start -= 1
                    if number_start > 0:
                        point = number_start

                append_line(rest_text[:point])
                rest_text = rest_text[point:]
        return final_lines

    def text_to_image(
        self,
        text_str: str,
        save_as='temp.png',
        width=800,
        query=None,
        *,
        font_path=None,
    ):
        width = int(width)
        if width < 1:
            raise _TextToImageCapacityError('Text-to-image width must be positive')
        font = self.get_font(
            font_path if font_path is not None else query.pipeline_config['output']['long-text-processing']['font-path']
        )
        text_width = max(width - 80, 1)
        final_lines = self._split_text_lines(text_str, text_width, font)
        image_height = max(280, len(final_lines) * 35 + 65)
        if width * image_height > _MAX_TEXT_TO_IMAGE_PIXELS:
            raise _TextToImageCapacityError(f'Text-to-image canvas exceeds the {_MAX_TEXT_TO_IMAGE_PIXELS}-pixel limit')
        # 准备画布
        img = Image.new('RGBA', (width, image_height), (255, 255, 255, 255))
        try:
            draw = ImageDraw.Draw(img, mode='RGBA')

            self.ap.logger.debug('正在绘制图片...')
            offset_x = 20
            offset_y = 30
            for line_number, final_line in enumerate(final_lines):
                draw.text(
                    (offset_x, offset_y + 35 * line_number),
                    final_line,
                    fill=(0, 0, 0),
                    font=font,
                )

            self.ap.logger.debug('正在保存图片...')
            img.save(save_as, format='PNG')
        finally:
            img.close()

        return save_as
