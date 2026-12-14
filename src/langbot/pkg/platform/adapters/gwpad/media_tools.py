"""Optional local conversions. Only caller-supplied bytes enter the decoder."""

import asyncio
import base64
import math
import re
import shutil
import tempfile
from pathlib import Path

from .client import GWPadError


class GWPadMediaDependencyError(GWPadError):
    """Optional tools for media conversion are unavailable."""


def _ffmpeg():
    binary = shutil.which('ffmpeg')
    if binary:
        return binary
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        raise GWPadMediaDependencyError('Install imageio-ffmpeg or FFmpeg for GWPad media conversion') from None


async def _convert(source: Path, *options: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        _ffmpeg(),
        '-nostdin',
        '-hide_banner',
        '-loglevel',
        'info',
        '-nostats',
        '-xerror',
        '-protocol_whitelist',
        'file',
        '-format_whitelist',
        'mov,mp3,wav,ogg,flac,aac,amr,matroska',
        '-threads',
        '2',
        '-i',
        str(source),
        *options,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(60):
            _, log = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise GWPadError('GWPad cannot decode this media')
    return log


def _encode(path: Path) -> list[tuple[bytes, int]]:
    try:
        import pilk
    except ImportError:
        raise GWPadMediaDependencyError('Install pilk for GWPad SILK encoding') from None
    result = []
    with path.open('rb') as stream:
        # 24 kHz mono PCM, two bytes/sample. Pad only the final 20 ms frame.
        while data := stream.read(48000 * 58):
            pcm = path.with_suffix('.segment')
            pcm.write_bytes(data.ljust(math.ceil(len(data) / 960) * 960, b'\0'))
            silk = path.with_suffix('.silk')
            pilk.encode(str(pcm), str(silk), pcm_rate=24000, tencent=True)
            payload = silk.read_bytes()
            if not payload.startswith(b'\x02#!SILK_V3') or len(payload) <= 10:
                raise GWPadError('Invalid SILK output')
            result.append((payload, math.ceil(len(data) / 960) * 20))
    if not result:
        raise GWPadError('Empty GWPad voice')
    return result


async def voice_segments(data: bytes):
    with tempfile.TemporaryDirectory(prefix='gwpad-audio-') as folder:
        source = Path(folder) / 'voice'
        pcm = Path(folder) / 'voice.pcm'
        await asyncio.to_thread(source.write_bytes, data)
        await _convert(source, '-map', '0:a:0', '-ac', '1', '-ar', '24000', '-f', 's16le', str(pcm))
        return await asyncio.to_thread(_encode, pcm)


async def video_params(params: dict) -> dict:
    if 'thumbnail_base64' in params and 'duration_seconds' in params:
        return params
    raw = params.get('video_base64')
    if not isinstance(raw, str) or not raw:
        raise ValueError('Missing GWPad video data')
    with tempfile.TemporaryDirectory(prefix='gwpad-video-') as folder:
        source = Path(folder) / 'clip.mp4'
        cover = Path(folder) / 'preview.jpg'
        await asyncio.to_thread(source.write_bytes, base64.b64decode(raw, validate=True))
        log = await _convert(
            source,
            '-map',
            '0:v:0',
            '-frames:v',
            '1',
            '-vf',
            'scale=480:480:force_original_aspect_ratio=decrease',
            '-q:v',
            '3',
            str(cover),
        )
        params = dict(params)
        if 'thumbnail_base64' not in params:
            if not cover.is_file():
                raise GWPadError('No usable GWPad video frame')
            params['thumbnail_base64'] = base64.b64encode(cover.read_bytes()).decode()
        if 'duration_seconds' not in params:
            match = re.search(rb'Duration: (\d+):(\d+):(\d+(?:\.\d+)?)', log)
            if not match:
                raise GWPadError('Provide duration_seconds for video without duration metadata')
            h, m, s = match.groups()
            params['duration_seconds'] = math.ceil(int(h) * 3600 + int(m) * 60 + float(s))
        return params
