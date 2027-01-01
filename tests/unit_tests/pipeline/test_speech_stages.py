from __future__ import annotations

import base64
import io
from typing import Any
from unittest.mock import AsyncMock, Mock
import wave

from langbot_plugin.api.entities.builtin.pipeline.query import Query
import langbot_plugin.api.entities.builtin.platform.message as platform_message
import pytest

from langbot.pkg.pipeline.entities import ResultType
from langbot.pkg.pipeline.speech import speech as speech_module


def _create_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b'\x00' * 3200)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_asr_disabled_continues(mock_app, sample_query):
    sample_query.pipeline_config = {
        'speech': {
            'speech-recognition': {
                'enable': False,
                'model': 'asr-model-uuid',
            }
        }
    }
    stage = speech_module.SpeechRecognitionStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'SpeechRecognitionStage')
    assert result.result_type == ResultType.CONTINUE


@pytest.mark.asyncio
async def test_asr_no_voice_continues(mock_app, sample_query):
    sample_query.pipeline_config = {
        'speech': {
            'speech-recognition': {
                'enable': True,
                'model': 'asr-model-uuid',
            }
        }
    }
    sample_query.message_chain = platform_message.MessageChain([platform_message.Plain(text='hello')])
    stage = speech_module.SpeechRecognitionStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'SpeechRecognitionStage')
    assert result.result_type == ResultType.CONTINUE


@pytest.mark.asyncio
async def test_asr_max_duration_exceeded_notify_stops(mock_app, sample_query):
    sample_query.pipeline_config = {
        'speech': {
            'speech-recognition': {
                'enable': True,
                'model': 'asr-model-uuid',
                'max-duration': 30,
                'on-failure': 'notify',
            }
        }
    }
    sample_query.message_chain = platform_message.MessageChain(
        [platform_message.Voice(base64='dummy', length=45)]
    )
    stage = speech_module.SpeechRecognitionStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'SpeechRecognitionStage')
    assert result.result_type == ResultType.INTERRUPT
    assert result.user_notice == 'Voice message exceeds maximum duration.'


@pytest.mark.asyncio
async def test_asr_max_duration_exceeded_ignore_continues(mock_app, sample_query):
    sample_query.pipeline_config = {
        'speech': {
            'speech-recognition': {
                'enable': True,
                'model': 'asr-model-uuid',
                'max-duration': 30,
                'on-failure': 'ignore',
            }
        }
    }
    sample_query.message_chain = platform_message.MessageChain(
        [platform_message.Voice(base64='dummy', length=45)]
    )
    stage = speech_module.SpeechRecognitionStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'SpeechRecognitionStage')
    assert result.result_type == ResultType.CONTINUE


@pytest.mark.asyncio
async def test_asr_success_replaces_voice(mock_app, sample_query):
    wav_bytes = _create_wav_bytes()
    b64_str = base64.b64encode(wav_bytes).decode('ascii')
    sample_query.pipeline_config = {
        'speech': {
            'speech-recognition': {
                'enable': True,
                'model': 'asr-model-uuid',
                'keep-original-voice': False,
                'max-duration': 60,
            }
        }
    }
    sample_query.message_chain = platform_message.MessageChain([platform_message.Voice(base64=b64_str)])

    mock_asr_model = Mock()
    mock_asr_model.execution_context = Mock()
    mock_asr_model.provider = Mock()
    mock_asr_model.provider.invoke_asr = AsyncMock(return_value='Transcribed voice message')
    mock_app.model_mgr.get_asr_model_by_uuid = AsyncMock(return_value=mock_asr_model)

    stage = speech_module.SpeechRecognitionStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'SpeechRecognitionStage')

    assert result.result_type == ResultType.CONTINUE
    assert sample_query.variables['_input_was_voice'] is True
    assert sample_query.variables['voice_transcript'] == 'Transcribed voice message'
    assert len(sample_query.message_chain) == 1
    assert isinstance(sample_query.message_chain[0], platform_message.Plain)
    assert sample_query.message_chain[0].text == 'Transcribed voice message'


@pytest.mark.asyncio
async def test_asr_success_keep_original_voice(mock_app, sample_query):
    wav_bytes = _create_wav_bytes()
    b64_str = base64.b64encode(wav_bytes).decode('ascii')
    sample_query.pipeline_config = {
        'speech': {
            'speech-recognition': {
                'enable': True,
                'model': 'asr-model-uuid',
                'keep-original-voice': True,
                'max-duration': 60,
            }
        }
    }
    sample_query.message_chain = platform_message.MessageChain([platform_message.Voice(base64=b64_str)])

    mock_asr_model = Mock()
    mock_asr_model.execution_context = Mock()
    mock_asr_model.provider = Mock()
    mock_asr_model.provider.invoke_asr = AsyncMock(return_value='Transcribed voice message')
    mock_app.model_mgr.get_asr_model_by_uuid = AsyncMock(return_value=mock_asr_model)

    stage = speech_module.SpeechRecognitionStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'SpeechRecognitionStage')

    assert result.result_type == ResultType.CONTINUE
    assert len(sample_query.message_chain) == 2
    assert isinstance(sample_query.message_chain[0], platform_message.Voice)
    assert isinstance(sample_query.message_chain[1], platform_message.Plain)
    assert sample_query.message_chain[1].text == 'Transcribed voice message'


@pytest.mark.asyncio
@pytest.mark.parametrize('keep', [False, True])
async def test_asr_multiple_voices_preserve_order(mock_app, sample_query, monkeypatch, keep):
    config = {'enable': True, 'model': 'asr', 'keep-original-voice': keep}
    sample_query.pipeline_config = {'speech': {'speech-recognition': config}}
    first = platform_message.Voice(base64='first')
    second = platform_message.Voice(base64='second')
    middle = platform_message.Plain(text='between')
    sample_query.message_chain = platform_message.MessageChain([first, middle, second])
    extract = AsyncMock(side_effect=lambda voice: (voice.base64.encode(), 'wav'))
    monkeypatch.setattr(speech_module.audio_utils, 'extract_voice_bytes', extract)
    model = Mock()
    model.provider.invoke_asr = AsyncMock(side_effect=lambda **kwargs: kwargs['audio'].decode().upper())
    mock_app.model_mgr.get_asr_model_by_uuid = AsyncMock(return_value=model)

    result = await speech_module.SpeechRecognitionStage(mock_app).process(sample_query, 'SpeechRecognitionStage')

    assert result.result_type == ResultType.CONTINUE
    assert sample_query.variables['voice_transcript'] == 'FIRST\nSECOND'
    one, two = platform_message.Plain(text='FIRST'), platform_message.Plain(text='SECOND')
    assert list(sample_query.message_chain) == ([first, one, middle, second, two] if keep else [one, middle, two])
    mock_app.model_mgr.get_asr_model_by_uuid.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('policy', ['notify', 'ignore'])
@pytest.mark.parametrize('too_long', [False, True])
async def test_asr_middle_voice_failure(mock_app, sample_query, monkeypatch, policy, too_long):
    config = {'enable': True, 'model': 'asr', 'max-duration': 30, 'on-failure': policy}
    sample_query.pipeline_config = {'speech': {'speech-recognition': config}}
    voices = [platform_message.Voice(base64=str(i), length=45 if too_long and i == 2 else 1) for i in (1, 2, 3)]
    sample_query.message_chain = platform_message.MessageChain(voices)
    extract = AsyncMock(side_effect=lambda voice: (voice.base64.encode(), 'wav'))
    monkeypatch.setattr(speech_module.audio_utils, 'extract_voice_bytes', extract)
    model = Mock()
    model.provider.invoke_asr = AsyncMock(side_effect=['one', 'three'] if too_long else ['one', ValueError(), 'three'])
    mock_app.model_mgr.get_asr_model_by_uuid = AsyncMock(return_value=model)

    result = await speech_module.SpeechRecognitionStage(mock_app).process(sample_query, 'SpeechRecognitionStage')

    if policy == 'notify':
        assert result.result_type == ResultType.INTERRUPT
        assert list(sample_query.message_chain) == voices
        assert 'voice_transcript' not in sample_query.variables
        assert result.user_notice == (
            'Voice message exceeds maximum duration.' if too_long else 'Voice transcription failed.'
        )
    else:
        assert result.result_type == ResultType.CONTINUE
        assert sample_query.variables['voice_transcript'] == 'one\nthree'
        assert list(sample_query.message_chain) == [
            platform_message.Plain(text='one'),
            voices[1],
            platform_message.Plain(text='three'),
        ]
    if too_long:
        assert voices[1] not in [call.args[0] for call in extract.await_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize('policy', ['notify', 'ignore'])
@pytest.mark.parametrize('header', [b'#!AMR\n', b'\x02#!SILK_V3'], ids=['amr', 'silk'])
async def test_asr_missing_ffmpeg_preserves_unconverted_voice(
    mock_app: Any, sample_query: Query, monkeypatch: pytest.MonkeyPatch, policy: str, header: bytes
) -> None:
    config = {'enable': True, 'model': 'asr', 'on-failure': policy}
    sample_query.pipeline_config = {'speech': {'speech-recognition': config}}
    monkeypatch.setattr(speech_module.audio_utils, 'is_ffmpeg_available', lambda: False)
    monkeypatch.setattr(speech_module.audio_utils, 'is_silk_available', lambda: True)
    wav = _create_wav_bytes()
    # Only the header is needed for detection. No decoder should run without ffmpeg.
    voices = [platform_message.Voice(base64=base64.b64encode(data).decode('ascii')) for data in (wav, header, wav)]
    sample_query.message_chain = platform_message.MessageChain(voices)
    model = Mock()
    model.provider.invoke_asr = AsyncMock(side_effect=['first', 'last', 'unexpected'])
    mock_app.model_mgr.get_asr_model_by_uuid = AsyncMock(return_value=model)

    result = await speech_module.SpeechRecognitionStage(mock_app).process(sample_query, 'SpeechRecognitionStage')

    calls = model.provider.invoke_asr.await_args_list
    assert len(calls) == (1 if policy == 'notify' else 2)
    assert all(call.kwargs['audio'] == wav and call.kwargs['mime'] == 'audio/wav' for call in calls)
    if policy == 'notify':
        assert result.result_type == ResultType.INTERRUPT
        assert result.user_notice == 'Voice transcription failed.'
        assert list(sample_query.message_chain) == voices
        assert 'voice_transcript' not in sample_query.variables
    else:
        assert result.result_type == ResultType.CONTINUE
        assert sample_query.variables['voice_transcript'] == 'first\nlast'
        assert list(sample_query.message_chain) == [
            platform_message.Plain(text='first'),
            voices[1],
            platform_message.Plain(text='last'),
        ]


@pytest.mark.asyncio
async def test_asr_failure_notify_stops(mock_app, sample_query):
    wav_bytes = _create_wav_bytes()
    b64_str = base64.b64encode(wav_bytes).decode('ascii')
    sample_query.pipeline_config = {
        'speech': {
            'speech-recognition': {
                'enable': True,
                'model': 'asr-model-uuid',
                'on-failure': 'notify',
            }
        }
    }
    sample_query.message_chain = platform_message.MessageChain([platform_message.Voice(base64=b64_str)])

    mock_asr_model = Mock()
    mock_asr_model.execution_context = Mock()
    mock_asr_model.provider = Mock()
    mock_asr_model.provider.invoke_asr = AsyncMock(side_effect=RuntimeError('Transcription API error'))
    mock_app.model_mgr.get_asr_model_by_uuid = AsyncMock(return_value=mock_asr_model)

    stage = speech_module.SpeechRecognitionStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'SpeechRecognitionStage')

    assert result.result_type == ResultType.INTERRUPT
    assert result.user_notice == 'Voice transcription failed.'


@pytest.mark.asyncio
async def test_tts_disabled_continues(mock_app, sample_query):
    sample_query.pipeline_config = {
        'speech': {
            'text-to-speech': {
                'enable': False,
                'model': 'tts-model-uuid',
            }
        }
    }
    sample_query.resp_message_chain = [platform_message.MessageChain([platform_message.Plain(text='Hello')])]
    stage = speech_module.TextToSpeechStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'TextToSpeechStage')
    assert result.result_type == ResultType.CONTINUE


@pytest.mark.asyncio
async def test_tts_voice_input_only_skips_when_not_voice(mock_app, sample_query):
    sample_query.variables['_input_was_voice'] = False
    sample_query.pipeline_config = {
        'speech': {
            'text-to-speech': {
                'enable': True,
                'model': 'tts-model-uuid',
                'trigger': 'voice-input-only',
            }
        }
    }
    sample_query.resp_message_chain = [platform_message.MessageChain([platform_message.Plain(text='Hello')])]
    stage = speech_module.TextToSpeechStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'TextToSpeechStage')
    assert result.result_type == ResultType.CONTINUE
    assert len(sample_query.resp_message_chain[-1]) == 1
    assert isinstance(sample_query.resp_message_chain[-1][0], platform_message.Plain)


@pytest.mark.asyncio
async def test_tts_voice_omitted_when_not_configured(mock_app, sample_query):
    sample_query.pipeline_config = {
        'speech': {
            'text-to-speech': {
                'enable': True,
                'model': 'tts-model-uuid',
                'trigger': 'always',
                'output': 'voice-only',
            }
        }
    }
    sample_query.resp_message_chain = [
        platform_message.MessageChain([platform_message.Plain(text='Hello without voice')])
    ]

    mock_tts_model = Mock()
    mock_tts_model.execution_context = Mock()
    mock_tts_model.extra_args = {}
    mock_tts_model.model_entity = Mock(extra_args={})
    mock_tts_model.provider = Mock()
    mock_tts_model.provider.invoke_tts = AsyncMock(return_value=(b'fake-mp3', 'audio/mp3'))
    mock_app.model_mgr.get_tts_model_by_uuid = AsyncMock(return_value=mock_tts_model)

    stage = speech_module.TextToSpeechStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'TextToSpeechStage')

    assert result.result_type == ResultType.CONTINUE
    extra_args = mock_tts_model.provider.invoke_tts.call_args[1]['extra_args']
    assert 'voice' not in extra_args


@pytest.mark.asyncio
async def test_tts_failure_on_failure_fallback_and_notify(mock_app, sample_query):
    # Test on-failure=fallback
    sample_query.pipeline_config = {
        'speech': {
            'text-to-speech': {
                'enable': True,
                'model': 'tts-model-uuid',
                'trigger': 'always',
                'on-failure': 'fallback',
            }
        }
    }
    sample_query.resp_message_chain = [
        platform_message.MessageChain([platform_message.Plain(text='Fallback test')])
    ]

    mock_tts_model = Mock()
    mock_tts_model.execution_context = Mock()
    mock_tts_model.extra_args = {}
    mock_tts_model.model_entity = Mock(extra_args={})
    mock_tts_model.provider = Mock()
    mock_tts_model.provider.invoke_tts = AsyncMock(side_effect=RuntimeError('TTS provider error'))
    mock_app.model_mgr.get_tts_model_by_uuid = AsyncMock(return_value=mock_tts_model)

    stage = speech_module.TextToSpeechStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'TextToSpeechStage')

    assert result.result_type == ResultType.CONTINUE
    assert not result.user_notice
    assert isinstance(sample_query.resp_message_chain[-1][0], platform_message.Plain)

    # Test on-failure=notify
    sample_query.pipeline_config['speech']['text-to-speech']['on-failure'] = 'notify'
    result = await stage.process(sample_query, 'TextToSpeechStage')
    assert result.result_type == ResultType.CONTINUE
    assert result.user_notice == 'Voice synthesis failed.'
    assert isinstance(sample_query.resp_message_chain[-1][0], platform_message.Plain)


@pytest.mark.asyncio
async def test_tts_voice_only_success(mock_app, sample_query):
    sample_query.variables['_input_was_voice'] = True
    sample_query.pipeline_config = {
        'speech': {
            'text-to-speech': {
                'enable': True,
                'model': 'tts-model-uuid',
                'trigger': 'voice-input-only',
                'output': 'voice-only',
            }
        }
    }
    sample_query.resp_message_chain = [
        platform_message.MessageChain([platform_message.Plain(text='**Hello** [world](https://example.com)!')])
    ]

    mock_tts_model = Mock()
    mock_tts_model.execution_context = Mock()
    mock_tts_model.extra_args = {'voice': 'alloy'}
    mock_tts_model.provider = Mock()
    mock_tts_model.provider.invoke_tts = AsyncMock(return_value=(b'fake-mp3-audio-content', 'audio/mp3'))
    mock_app.model_mgr.get_tts_model_by_uuid = AsyncMock(return_value=mock_tts_model)

    stage = speech_module.TextToSpeechStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'TextToSpeechStage')

    assert result.result_type == ResultType.CONTINUE
    assert len(sample_query.resp_message_chain[-1]) == 1
    voice_comp = sample_query.resp_message_chain[-1][0]
    assert isinstance(voice_comp, platform_message.Voice)
    assert voice_comp.base64.startswith('data:audio/mp3;base64,')
    mock_tts_model.provider.invoke_tts.assert_called_once()
    assert mock_tts_model.provider.invoke_tts.call_args[1]['text'] == 'Hello world!'


@pytest.mark.asyncio
async def test_tts_streamed_wav_reports_playable_seconds(mock_app, sample_query):
    config = {'enable': True, 'model': 'tts-model-uuid', 'trigger': 'always', 'output': 'voice-only'}
    sample_query.pipeline_config = {'speech': {'text-to-speech': config}}
    sample_query.resp_message_chain = [platform_message.MessageChain([platform_message.Plain(text='Hello')])]
    sample = _create_wav_bytes()
    unknown = b'\xff' * 4
    stream = b'RIFF' + unknown + sample[8:40] + unknown + sample[44:] * 20
    model = Mock(extra_args={})
    model.provider.invoke_tts = AsyncMock(return_value=(stream, 'audio/wav'))
    mock_app.model_mgr.get_tts_model_by_uuid = AsyncMock(return_value=model)

    stage = speech_module.TextToSpeechStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    await stage.process(sample_query, 'TextToSpeechStage')

    voice = sample_query.resp_message_chain[-1][0]
    assert isinstance(voice, platform_message.Voice)
    assert voice.length == 2


@pytest.mark.asyncio
async def test_tts_voice_and_text_success(mock_app, sample_query):
    sample_query.pipeline_config = {
        'speech': {
            'text-to-speech': {
                'enable': True,
                'model': 'tts-model-uuid',
                'trigger': 'always',
                'output': 'voice-and-text',
            }
        }
    }
    sample_query.resp_message_chain = [
        platform_message.MessageChain([platform_message.Plain(text='Response with both voice and text')])
    ]

    mock_tts_model = Mock()
    mock_tts_model.execution_context = Mock()
    mock_tts_model.extra_args = {}
    mock_tts_model.provider = Mock()
    mock_tts_model.provider.invoke_tts = AsyncMock(return_value=(b'fake-audio', 'audio/mp3'))
    mock_app.model_mgr.get_tts_model_by_uuid = AsyncMock(return_value=mock_tts_model)

    stage = speech_module.TextToSpeechStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'TextToSpeechStage')

    assert result.result_type == ResultType.CONTINUE
    assert len(sample_query.resp_message_chain[-1]) == 2
    assert isinstance(sample_query.resp_message_chain[-1][0], platform_message.Plain)
    assert isinstance(sample_query.resp_message_chain[-1][1], platform_message.Voice)


@pytest.mark.asyncio
async def test_tts_max_text_length_fallback(mock_app, sample_query):
    sample_query.pipeline_config = {
        'speech': {
            'text-to-speech': {
                'enable': True,
                'model': 'tts-model-uuid',
                'trigger': 'always',
                'max-text-length': 10,
            }
        }
    }
    sample_query.resp_message_chain = [
        platform_message.MessageChain([platform_message.Plain(text='This is a long response text exceeding 10 chars')])
    ]

    mock_tts_model = Mock()
    mock_app.model_mgr.get_tts_model_by_uuid = AsyncMock(return_value=mock_tts_model)

    stage = speech_module.TextToSpeechStage(mock_app)
    await stage.initialize(sample_query.pipeline_config)
    result = await stage.process(sample_query, 'TextToSpeechStage')

    assert result.result_type == ResultType.CONTINUE
    assert len(sample_query.resp_message_chain[-1]) == 1
    assert isinstance(sample_query.resp_message_chain[-1][0], platform_message.Plain)


