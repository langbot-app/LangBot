from __future__ import annotations

import io
import subprocess
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import wave

import langbot_plugin.api.entities.builtin.platform.message as platform_message

from langbot.pkg.utils import audio as audio_utils


def _create_sample_wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b'\x00' * 3200)
    return buf.getvalue()


def _mp3_frame(version: int, bitrate_idx: int, kbps: int, rate_idx: int, sample_rate: int) -> bytes:
    """Build a silent Layer III frame. version is 3 for MPEG-1, 2 for MPEG-2 and 0 for MPEG-2.5."""
    header = bytes([0xFF, 0xE3 | version << 3, bitrate_idx << 4 | rate_idx << 2, 0xC4])
    samples = 1152 if version == 3 else 576
    return header.ljust(samples // 8 * kbps * 1000 // sample_rate, b'\x00')


class TestAudioUtils(unittest.IsolatedAsyncioTestCase):
    def test_detect_audio_format(self):
        sample_wav = _create_sample_wav()
        self.assertEqual(audio_utils.detect_audio_format(sample_wav), 'wav')
        self.assertEqual(audio_utils.detect_audio_format(b'#!AMR\n12345'), 'amr')
        self.assertEqual(audio_utils.detect_audio_format(b'#!SILK_V3\n'), 'silk')
        self.assertEqual(audio_utils.detect_audio_format(b'\x02#!SILK_V3\n'), 'silk')
        self.assertEqual(audio_utils.detect_audio_format(b'OggS\x00\x02...OpusHead...'), 'opus')
        self.assertEqual(audio_utils.detect_audio_format(b'OggS\x00\x02...'), 'ogg')
        self.assertEqual(audio_utils.detect_audio_format(b'ID3\x03\x00\x00'), 'mp3')
        self.assertEqual(audio_utils.detect_audio_format(b'\xff\xfb\x90\x64'), 'mp3')
        self.assertEqual(audio_utils.detect_audio_format(bytes.fromhex('fff15840039ffc')), 'aac')
        self.assertEqual(audio_utils.detect_audio_format(b'fLaC\x00\x00'), 'flac')
        self.assertEqual(audio_utils.detect_audio_format(b''), 'unknown')
        self.assertEqual(audio_utils.detect_audio_format(b'12'), 'unknown')

    def test_estimate_adts_aac_duration(self):
        # One AAC frame at 24 kHz has 1024 samples and a 28-byte ADTS frame length.
        frame = bytes.fromhex('fff15840039ffc').ljust(28, b'\x00')
        self.assertEqual(audio_utils.estimate_audio_duration(frame * 25), 1.07)
        self.assertEqual(audio_utils.estimate_audio_duration(frame * 25 + frame[:-1]), 1.07)

    def test_estimate_streamed_wav_duration(self):
        # ffmpeg cannot seek back to fill in either size on a pipe.
        sample = _create_sample_wav()
        unknown = b'\xff' * 4
        stream = b'RIFF' + unknown + sample[8:40] + unknown + sample[44:] * 15
        self.assertEqual(audio_utils.estimate_audio_duration(stream), 1.5)

    def test_estimate_wav_duration_excludes_metadata_and_padding(self):
        sample = _create_sample_wav()
        # Odd chunks have one padding byte. Only the data chunk holds samples.
        junk = b'JUNK' + (3).to_bytes(4, 'little') + b'abc\x00'
        tail = b'JUNK' + (32000).to_bytes(4, 'little') + bytes(32000)
        body = b'WAVE' + junk + sample[12:] + tail
        wav = b'RIFF' + len(body).to_bytes(4, 'little') + body
        self.assertEqual(audio_utils.estimate_audio_duration(wav), 0.1)

    def test_estimate_mp3_duration_below_32_khz(self):
        # The usual text-to-speech output: MPEG-2 at 24 kHz, where bitrate index 6 is 48 kbps and not 80.
        speech = _mp3_frame(2, 6, 48, 1, 24000) * 250
        self.assertEqual(audio_utils.estimate_audio_duration(speech), 6.0)
        # MPEG-2.5 at 8 kHz, with an ID3 tag before the audio.
        phone = b'ID3\x04\x00\x00\x00\x00\x00\x05' + bytes(5) + _mp3_frame(0, 1, 8, 2, 8000) * 100
        self.assertEqual(audio_utils.estimate_audio_duration(phone), 7.2)

    def test_estimate_mp3_duration_with_variable_bitrate(self):
        quiet = _mp3_frame(3, 1, 32, 1, 48000)
        loud = _mp3_frame(3, 14, 320, 1, 48000)
        self.assertEqual(audio_utils.estimate_audio_duration(quiet * 50 + loud * 200), 6.0)
        self.assertEqual(audio_utils.estimate_audio_duration(loud * 200 + quiet * 50), 6.0)

    def test_estimate_mp3_duration_skips_what_is_not_audio(self):
        frame = _mp3_frame(3, 9, 128, 1, 48000)
        # Junk that looks like a frame header, an ID3v1 tag, and padding after the audio.
        # The first header states a reserved bitrate, so it can't be a frame at all.
        junk = b'\xff\xfb\xf0\x64' + b'\xff\xfb\x90\x64' + bytes(16)
        self.assertEqual(audio_utils.estimate_audio_duration(b'ID3' + bytes(7) + junk + frame * 125), 3.0)
        self.assertEqual(audio_utils.estimate_audio_duration(frame * 125 + b'TAG' + bytes(125)), 3.0)
        self.assertEqual(audio_utils.estimate_audio_duration(frame * 125 + bytes(50000)), 2.98)

    def test_estimate_mp3_duration_leaves_out_a_truncated_last_frame(self):
        # WeCom sends more than 60 seconds as a file, so a stray header must not add a frame.
        frame = _mp3_frame(2, 6, 48, 1, 24000)
        for tail in (b'', frame[:3], frame[:4], frame[:-1]):
            with self.subTest(tail=len(tail)):
                self.assertEqual(audio_utils.estimate_audio_duration(frame * 2500 + tail), 60.0)

    def test_is_ffmpeg_and_silk_available(self):
        with patch.object(audio_utils.shutil, 'which', return_value='/usr/bin/ffmpeg'):
            self.assertTrue(audio_utils.is_ffmpeg_available())
        with (
            patch.object(audio_utils.shutil, 'which', return_value=None),
            patch.object(audio_utils.os.path, 'isfile', return_value=False),
            patch.dict('sys.modules', {'imageio_ffmpeg': None}),
        ):
            self.assertFalse(audio_utils.is_ffmpeg_available())
        with patch.object(audio_utils.importlib.util, 'find_spec', return_value=object()):
            self.assertTrue(audio_utils.is_silk_available())
        with patch.object(audio_utils.importlib.util, 'find_spec', return_value=None):
            self.assertFalse(audio_utils.is_silk_available())

    @unittest.skipUnless(audio_utils.is_ffmpeg_available(), 'ffmpeg is not installed')
    async def test_transcode_audio_wav_to_mp3_and_ogg(self):
        sample_wav = _create_sample_wav()
        mp3_bytes = await audio_utils.transcode_audio(sample_wav, 'mp3', 'wav')
        self.assertTrue(len(mp3_bytes) > 0)
        self.assertEqual(audio_utils.detect_audio_format(mp3_bytes), 'mp3')

        ogg_bytes = await audio_utils.transcode_audio(sample_wav, 'ogg', 'wav')
        self.assertTrue(len(ogg_bytes) > 0)
        fmt = audio_utils.detect_audio_format(ogg_bytes)
        self.assertIn(fmt, ('ogg', 'opus'))

    @unittest.skipUnless(audio_utils.is_ffmpeg_available(), 'ffmpeg is not installed')
    async def test_transcode_detected_adts_aac_to_wav(self):
        import base64

        result = subprocess.run(
            [
                audio_utils.get_ffmpeg_cmd(),
                '-hide_banner',
                '-loglevel',
                'error',
                '-i',
                'pipe:0',
                '-c:a',
                'aac',
                '-f',
                'adts',
                'pipe:1',
            ],
            input=_create_sample_wav(),
            capture_output=True,
            check=True,
        )
        voice = platform_message.Voice(
            base64='data:audio/aac;base64,' + base64.b64encode(result.stdout).decode('ascii')
        )
        data, fmt = await audio_utils.extract_voice_bytes(voice)
        self.assertEqual(data, result.stdout)
        self.assertEqual(fmt, 'aac')
        self.assertGreater(audio_utils.estimate_audio_duration(data), 0)

        wav_bytes = await audio_utils.transcode_audio(data, 'wav', fmt)
        with wave.open(io.BytesIO(wav_bytes), 'rb') as wav:
            self.assertTrue(wav.readframes(100))

    async def test_transcode_same_format_returns_input(self):
        sample_wav = _create_sample_wav()
        result = await audio_utils.transcode_audio(sample_wav, 'wav', 'wav')
        self.assertEqual(result, sample_wav)

    def test_transcode_missing_ffmpeg_raises_error(self):
        sample_wav = _create_sample_wav()
        with patch.object(audio_utils, 'is_ffmpeg_available', return_value=False):
            with self.assertRaises(audio_utils.AudioDependencyError):
                audio_utils.transcode_audio_sync(sample_wav, 'mp3', 'wav')

    def test_transcode_missing_silk_raises_error(self):
        sample_wav = _create_sample_wav()
        with patch.object(audio_utils, 'is_silk_available', return_value=False):
            with self.assertRaises(audio_utils.AudioDependencyError):
                audio_utils.transcode_audio_sync(sample_wav, 'silk', 'wav')

    async def test_extract_voice_bytes_from_base64(self):
        import base64

        sample_wav = _create_sample_wav()
        b64_raw = base64.b64encode(sample_wav).decode('ascii')
        voice_raw = platform_message.Voice(base64=b64_raw)
        data, fmt = await audio_utils.extract_voice_bytes(voice_raw)
        self.assertEqual(data, sample_wav)
        self.assertEqual(fmt, 'wav')

        data_uri = f'data:audio/wav;base64,{b64_raw}'
        voice_uri = platform_message.Voice(base64=data_uri)
        data2, fmt2 = await audio_utils.extract_voice_bytes(voice_uri)
        self.assertEqual(data2, sample_wav)
        self.assertEqual(fmt2, 'wav')

    async def test_extract_voice_bytes_from_url(self):
        sample_wav = _create_sample_wav()
        response = AsyncMock()
        response.read.return_value = sample_wav
        session = MagicMock()
        session.get.return_value.__aenter__.return_value = response

        voice = platform_message.Voice(url='https://example.com/voice.wav')
        with patch('langbot.pkg.utils.httpclient.get_session', return_value=session):
            data, fmt = await audio_utils.extract_voice_bytes(voice)

        self.assertEqual(data, sample_wav)
        self.assertEqual(fmt, 'wav')
        session.get.assert_called_once_with('https://example.com/voice.wav')
