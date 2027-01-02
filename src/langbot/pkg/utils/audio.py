from __future__ import annotations

import asyncio
import base64
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import typing

if typing.TYPE_CHECKING:
    import langbot_plugin.api.entities.builtin.platform.message as platform_message


class AudioDependencyError(RuntimeError):
    """Raised when an audio transcoding tool or optional dependency is missing or fails."""

    pass


def _safe_tempdir() -> str | None:
    """Return a valid temporary directory path even if TMPDIR was pointed to a deleted directory."""
    current = tempfile.gettempdir()
    if not os.path.isdir(current):
        tempfile.tempdir = None
        for candidate in ('/tmp', '/var/tmp'):
            if os.path.isdir(candidate):
                tempfile.tempdir = candidate
                return candidate
        current = tempfile.gettempdir()
    return current if os.path.isdir(current) else None


def get_ffmpeg_cmd() -> str:
    """Get the path to the ffmpeg executable."""
    cmd = shutil.which('ffmpeg')
    if cmd:
        return cmd
    venv_ffmpeg = os.path.join(os.path.dirname(sys.executable), 'ffmpeg')
    if os.path.isfile(venv_ffmpeg) and os.access(venv_ffmpeg, os.X_OK):
        return venv_ffmpeg
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, Exception):
        return 'ffmpeg'


def is_ffmpeg_available() -> bool:
    """Check if the ffmpeg command line tool is installed and available."""
    if shutil.which('ffmpeg') is not None:
        return True
    venv_ffmpeg = os.path.join(os.path.dirname(sys.executable), 'ffmpeg')
    if os.path.isfile(venv_ffmpeg) and os.access(venv_ffmpeg, os.X_OK):
        return True
    try:
        import imageio_ffmpeg

        return bool(imageio_ffmpeg.get_ffmpeg_exe())
    except (ImportError, Exception):
        return False


def is_silk_available() -> bool:
    """Check if the pilk library is installed."""
    return importlib.util.find_spec('pilk') is not None


_ADTS_SAMPLE_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)


def _adts_frame(data: bytes, pos: int) -> tuple[int, float] | None:
    """Return the byte length and duration of an AAC ADTS frame from its header."""
    if pos + 7 > len(data) or data[pos] != 0xFF or data[pos + 1] & 0xF6 != 0xF0:
        return None
    rate_index = (data[pos + 2] >> 2) & 0x0F
    if rate_index >= len(_ADTS_SAMPLE_RATES):
        return None
    length = (data[pos + 3] & 3) << 11 | data[pos + 4] << 3 | data[pos + 5] >> 5
    header_length = 7 if data[pos + 1] & 1 else 9
    if length < header_length:
        return None
    samples = 1024 * ((data[pos + 6] & 3) + 1)
    return length, samples / _ADTS_SAMPLE_RATES[rate_index]


def detect_audio_format(data: bytes) -> str:
    """Detect audio format from magic bytes."""
    if not data or len(data) < 4:
        return 'unknown'

    if data.startswith(b'#!AMR'):
        return 'amr'

    if data.startswith(b'\x02#!SILK_V3') or data.startswith(b'#!SILK_V3'):
        return 'silk'

    if data.startswith(b'RIFF') and len(data) >= 12 and data[8:12] == b'WAVE':
        return 'wav'

    if data.startswith(b'OggS'):
        if b'OpusHead' in data[:100]:
            return 'opus'
        return 'ogg'

    if data.startswith(b'ID3'):
        return 'mp3'

    # ADTS has a 12-bit sync word and a zero layer field, unlike MPEG audio.
    if _adts_frame(data, 0) is not None:
        return 'aac'

    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return 'mp3'

    if data.startswith(b'fLaC'):
        return 'flac'

    if len(data) >= 8 and data[4:8] == b'ftyp':
        return 'm4a'

    return 'unknown'


def transcode_audio_sync(
    audio_bytes: bytes,
    target_format: str,
    source_format: str | None = None,
) -> bytes:
    """Synchronously transcode audio bytes to target_format."""
    target_format = target_format.lower().lstrip('.')
    if target_format == 'opus':
        target_format = 'ogg'

    if not source_format or source_format == 'unknown':
        source_format = detect_audio_format(audio_bytes)

    if source_format == 'opus':
        source_format = 'ogg'

    if source_format == target_format and source_format != 'unknown':
        return audio_bytes

    # Handle SILK decoding
    if source_format == 'silk':
        if not is_silk_available():
            raise AudioDependencyError(
                "Transcoding SILK audio requires 'pilk'. Install it via 'pip install pilk' or 'pip install langbot[audio]'."
            )
        if not is_ffmpeg_available():
            raise AudioDependencyError("Transcoding requires 'ffmpeg' which is not installed on the system.")

        import pilk

        with tempfile.TemporaryDirectory(dir=_safe_tempdir()) as tmpdir:
            silk_path = os.path.join(tmpdir, 'input.silk')
            pcm_path = os.path.join(tmpdir, 'decoded.pcm')
            with open(silk_path, 'wb') as f:
                f.write(audio_bytes)

            try:
                pilk.decode(silk_path, pcm_path)
            except Exception as exc:
                raise AudioDependencyError(f'Failed to decode SILK audio: {exc}') from exc

            # Convert PCM to target format via ffmpeg
            cmd = [get_ffmpeg_cmd(), '-y', '-f', 's16le', '-ar', '24000', '-ac', '1', '-i', pcm_path]
            if target_format == 'mp3':
                cmd.extend(['-f', 'mp3'])
            elif target_format == 'ogg':
                cmd.extend(['-c:a', 'libopus', '-f', 'ogg'])
            elif target_format == 'wav':
                cmd.extend(['-f', 'wav'])
            elif target_format == 'amr':
                cmd.extend(['-ar', '8000', '-ac', '1', '-c:a', 'libopencore_amrnb', '-f', 'amr'])
            else:
                cmd.extend(['-f', target_format])
            cmd.append('pipe:1')

            proc = subprocess.run(cmd, capture_output=True)
            if proc.returncode != 0:
                raise AudioDependencyError(
                    f'ffmpeg conversion failed from silk(pcm) to {target_format}: {proc.stderr.decode("utf-8", errors="replace")}'
                )
            return proc.stdout

    # Handle SILK encoding
    if target_format == 'silk':
        if not is_silk_available():
            raise AudioDependencyError(
                "Transcoding to SILK requires 'pilk'. Install it via 'pip install pilk' or 'pip install langbot[audio]'."
            )
        if not is_ffmpeg_available():
            raise AudioDependencyError("Transcoding requires 'ffmpeg' which is not installed on the system.")

        import pilk

        # Convert source audio to PCM s16le, 24000Hz, mono
        cmd = [get_ffmpeg_cmd(), '-y']
        if source_format and source_format != 'unknown':
            cmd.extend(['-f', source_format])
        cmd.extend(['-i', 'pipe:0', '-f', 's16le', '-ar', '24000', '-ac', '1', 'pipe:1'])

        proc = subprocess.run(cmd, input=audio_bytes, capture_output=True)
        if proc.returncode != 0:
            raise AudioDependencyError(
                f'ffmpeg conversion failed from {source_format} to pcm: {proc.stderr.decode("utf-8", errors="replace")}'
            )
        pcm_bytes = proc.stdout

        with tempfile.TemporaryDirectory(dir=_safe_tempdir()) as tmpdir:
            pcm_path = os.path.join(tmpdir, 'input.pcm')
            silk_path = os.path.join(tmpdir, 'output.silk')
            with open(pcm_path, 'wb') as f:
                f.write(pcm_bytes)

            try:
                pilk.encode(pcm_path, silk_path, pcm_rate=24000, tencent=True)
            except Exception as exc:
                raise AudioDependencyError(f'Failed to encode SILK audio: {exc}') from exc

            with open(silk_path, 'rb') as f:
                return f.read()

    # Standard ffmpeg transcoding
    if not is_ffmpeg_available():
        raise AudioDependencyError("Transcoding requires 'ffmpeg' which is not installed on the system.")

    cmd = [get_ffmpeg_cmd(), '-y']
    if source_format and source_format != 'unknown':
        cmd.extend(['-f', source_format])
    cmd.extend(['-i', 'pipe:0'])

    if target_format == 'mp3':
        cmd.extend(['-f', 'mp3'])
    elif target_format == 'ogg':
        cmd.extend(['-c:a', 'libopus', '-f', 'ogg'])
    elif target_format == 'wav':
        cmd.extend(['-f', 'wav'])
    elif target_format == 'amr':
        cmd.extend(['-ar', '8000', '-ac', '1', '-c:a', 'libopencore_amrnb', '-f', 'amr'])
    else:
        cmd.extend(['-f', target_format])
    cmd.append('pipe:1')

    proc = subprocess.run(cmd, input=audio_bytes, capture_output=True)
    if proc.returncode != 0:
        raise AudioDependencyError(
            f'ffmpeg conversion failed from {source_format} to {target_format}: {proc.stderr.decode("utf-8", errors="replace")}'
        )
    return proc.stdout


async def transcode_audio(
    audio_bytes: bytes,
    target_format: str,
    source_format: str | None = None,
) -> bytes:
    """Asynchronously transcode audio bytes to target_format."""
    return await asyncio.to_thread(transcode_audio_sync, audio_bytes, target_format, source_format)


async def extract_voice_bytes(voice: platform_message.Voice) -> tuple[bytes, str]:
    """Extract raw bytes and audio format from a platform_message.Voice component."""
    if voice.base64:
        b64_str = voice.base64
        format_hint = 'unknown'
        if b64_str.startswith('data:'):
            header, _, b64_str = b64_str.partition(',')
            if ';' in header:
                mime_part = header[5:].split(';')[0]
                if '/' in mime_part:
                    format_hint = mime_part.split('/')[-1]
        raw_bytes = await asyncio.to_thread(base64.b64decode, b64_str)
        detected = detect_audio_format(raw_bytes)
        if detected != 'unknown':
            return raw_bytes, detected
        # Only trust audio subtypes ffmpeg can parse; generic hints such as
        # "octet-stream" would make ffmpeg reject the input format.
        format_hint = {'mpeg': 'mp3', 'x-wav': 'wav', 'wave': 'wav', 'x-m4a': 'm4a', 'mp4': 'm4a'}.get(
            format_hint, format_hint
        )
        if format_hint not in ('wav', 'mp3', 'ogg', 'opus', 'amr', 'silk', 'flac', 'm4a', 'aac', 'webm'):
            format_hint = 'unknown'
        return raw_bytes, format_hint

    if voice.path:
        with open(voice.path, 'rb') as f:
            raw_bytes = await asyncio.to_thread(f.read)
        detected = detect_audio_format(raw_bytes)
        return raw_bytes, detected

    if voice.url:
        from . import httpclient

        session = httpclient.get_session()
        async with session.get(voice.url) as response:
            raw_bytes = await response.read()
        detected = detect_audio_format(raw_bytes)
        return raw_bytes, detected

    raise ValueError('Voice component contains no base64, path, or url')


# Layer III bitrates in kbps. MPEG-2 and MPEG-2.5, used below 32 kHz, have a table of their own.
_MP3_BITRATES = {
    True: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    False: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
# Sample rates by the version bits of the frame header: MPEG-2.5, MPEG-2 and MPEG-1.
_MP3_SAMPLE_RATES = {0: (11025, 12000, 8000), 2: (22050, 24000, 16000), 3: (44100, 48000, 32000)}


def _mp3_frame(data: bytes, pos: int) -> tuple[int, float] | None:
    """Return the byte length and the duration in seconds of the MP3 frame at pos, if there is one."""
    if pos + 4 > len(data) or data[pos] != 0xFF or data[pos + 1] & 0xE6 != 0xE2:
        return None
    version = (data[pos + 1] >> 3) & 3
    bitrate_idx = data[pos + 2] >> 4
    rate_idx = (data[pos + 2] >> 2) & 3
    if version not in _MP3_SAMPLE_RATES or not 0 < bitrate_idx < 15 or rate_idx == 3:
        return None
    sample_rate = _MP3_SAMPLE_RATES[version][rate_idx]
    samples = 1152 if version == 3 else 576
    padding = (data[pos + 2] >> 1) & 1
    length = samples // 8 * _MP3_BITRATES[version == 3][bitrate_idx] * 1000 // sample_rate + padding
    return length, samples / sample_rate


def _mp3_frames_duration(data: bytes, pos: int) -> float:
    """Add up the MP3 frames from pos on. Each frame states its own bitrate, so this holds for VBR too."""
    duration = 0.0
    while 0 <= pos < len(data):
        frame = _mp3_frame(data, pos)
        end = pos + frame[0] if frame else 0
        # Other bytes can look like a header, so a frame counts only when another one or the end follows.
        # A last frame that is cut off is not played, so it does not count either.
        at_end = end <= len(data) < end + 4
        if frame and (at_end or _mp3_frame(data, end) or data.startswith(b'TAG', end)):
            duration += frame[1]
            pos = end
        else:
            pos = data.find(b'\xff', pos + 1)
    return duration


def estimate_audio_duration(data: bytes, format_hint: str = 'unknown') -> float:
    """Estimate or calculate audio duration in seconds from raw bytes."""
    if not data:
        return 0.0

    fmt = detect_audio_format(data)
    if fmt == 'unknown':
        fmt = format_hint.lower().lstrip('.')

    if fmt == 'wav' and len(data) >= 44:
        byte_rate = 0
        pos = 12
        while pos + 8 <= len(data):
            chunk_id = data[pos : pos + 4]
            chunk_size = int.from_bytes(data[pos + 4 : pos + 8], byteorder='little')
            pos += 8
            if chunk_id == b'fmt ' and chunk_size >= 16 and pos + 16 <= len(data):
                byte_rate = int.from_bytes(data[pos + 8 : pos + 12], byteorder='little')
            elif chunk_id == b'data' and byte_rate > 0:
                # ffmpeg writes 0xffffffff when the output pipe cannot seek back to fill the size.
                payload_size = min(chunk_size, len(data) - pos)
                return max(0.1, round(payload_size / byte_rate, 2))
            # RIFF chunks are word-aligned. Padding is not counted in chunk_size.
            pos += chunk_size + chunk_size % 2

    if fmt == 'mp3':
        offset = 0
        if data.startswith(b'ID3') and len(data) >= 10:
            size = ((data[6] & 0x7F) << 21) | ((data[7] & 0x7F) << 14) | ((data[8] & 0x7F) << 7) | (data[9] & 0x7F)
            offset = 10 + size
        if offset < len(data):
            duration = _mp3_frames_duration(data, offset) or (len(data) - offset) * 8 / 128000
            return max(0.1, round(duration, 2))

    if fmt == 'aac':
        duration = 0.0
        pos = 0
        while (frame := _adts_frame(data, pos)) is not None:
            length, seconds = frame
            if pos + length > len(data):
                break
            duration += seconds
            pos += length
        if duration:
            return max(0.1, round(duration, 2))

    if fmt == 'silk':
        header_len = 10 if data.startswith(b'\x02#!SILK_V3') else (9 if data.startswith(b'#!SILK_V3') else 0)
        pos = header_len
        frames = 0
        while pos + 2 <= len(data):
            size = int.from_bytes(data[pos : pos + 2], byteorder='little')
            if size <= 0 or pos + 2 + size > len(data):
                break
            frames += 1
            pos += 2 + size
        if frames > 0:
            return max(0.1, round(frames * 0.02, 2))

    if fmt == 'amr':
        body_len = max(0, len(data) - 6)
        return max(0.1, round((body_len / 32) * 0.02, 2))

    if fmt in ('ogg', 'opus'):
        # The granule position of the last Ogg page is the total sample count.
        last_page = data.rfind(b'OggS')
        if last_page >= 0 and last_page + 14 <= len(data):
            granule = int.from_bytes(data[last_page + 6 : last_page + 14], byteorder='little')
            sample_rate = 0
            if fmt == 'opus':
                sample_rate = 48000
            else:
                vorbis = data.find(b'\x01vorbis')
                if vorbis >= 0 and vorbis + 16 <= len(data):
                    sample_rate = int.from_bytes(data[vorbis + 12 : vorbis + 16], byteorder='little')
            if sample_rate > 0 and 0 < granule < 2**62:
                return max(0.1, round(granule / sample_rate, 2))

    return 0.0
