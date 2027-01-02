"""Exercise both speech stages through runtime models with offline speech responses."""

from __future__ import annotations

import base64
import io
import logging
from types import SimpleNamespace
import wave

import pytest
from langbot_plugin.api.entities.builtin.platform.message import Image, MessageChain, Plain, Voice
from langbot_plugin.api.entities.builtin.provider.message import MessageChunk

from langbot.pkg.entity.persistence import model as models
from langbot.pkg.pipeline.entities import ResultType
from langbot.pkg.pipeline.speech.speech import SpeechRecognitionStage, TextToSpeechStage
from langbot.pkg.provider.modelmgr import requester
from langbot.pkg.provider.modelmgr.token import TokenManager
from tests.factories import text_query

pytestmark = pytest.mark.asyncio


def wav(marker, samples=16):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as recording:
        recording.setnchannels(1)
        recording.setsampwidth(2)
        recording.setframerate(16000)
        recording.writeframes(bytes([marker, 0]) * samples)
    return buf.getvalue()


def clip(marker, duration=1):
    return Voice(base64=base64.b64encode(wav(marker)).decode(), length=duration)


@pytest.fixture
def speech():
    app = SimpleNamespace(logger=logging.getLogger(__name__))
    calls = SimpleNamespace(recordings=[], replies=[], voice=None, fail=False, audio=b'spoken')
    query = text_query()
    config = {
        'speech-recognition': {'enable': True, 'model': 'asr', 'max-duration': 30},
        'text-to-speech': {'enable': True, 'model': 'tts', 'trigger': 'voice-input-only'},
    }
    query.pipeline_config = {'speech': config}

    def model(context, model_id, entity_type, runtime_type):
        provider_id = 'speech-provider'
        provider = requester.RuntimeProvider(
            context,
            models.ModelProvider(workspace_uuid=context.workspace_uuid, uuid=provider_id),
            TokenManager('local', ['test']),
            endpoint,
        )
        entity = entity_type(
            workspace_uuid=context.workspace_uuid,
            uuid=model_id,
            provider_uuid=provider_id,
            name=model_id,
            extra_args={'voice': calls.voice} if calls.voice else {},
        )
        return runtime_type(context, entity, provider)

    async def recognizer(context, model_id):
        assert model_id == 'asr'
        return model(context, model_id, models.ASRModel, requester.RuntimeASRModel)

    async def synthesizer(context, model_id):
        assert model_id == 'tts'
        return model(context, model_id, models.TTSModel, requester.RuntimeTTSModel)

    async def transcribe(*, audio, mime, **kwargs):
        calls.recordings.append((audio, mime))
        if audio == wav(2):
            raise RuntimeError('recognition unavailable')
        return {wav(1): ' first ', wav(3): 'last'}[audio]

    async def synthesize(*, text, extra_args, **kwargs):
        calls.replies.append((text, dict(extra_args)))
        if calls.fail:
            raise RuntimeError('synthesis unavailable')
        return calls.audio, 'audio/wav' if calls.audio.startswith(b'RIFF') else 'audio/mpeg'

    app.model_mgr = SimpleNamespace(get_asr_model_by_uuid=recognizer, get_tts_model_by_uuid=synthesizer)
    endpoint = SimpleNamespace(ap=app, invoke_asr=transcribe, invoke_tts=synthesize)
    return query, config, calls, SpeechRecognitionStage(app), TextToSpeechStage(app)


@pytest.mark.parametrize('keep,output', [(False, 'voice-only'), (True, 'voice-and-text')])
async def test_voice_turn_preserves_recording_order_and_non_text_replies(speech, keep, output):
    query, config, calls, asr, tts = speech
    config['speech-recognition']['keep-original-voice'] = keep
    config['text-to-speech'].update(output=output, **{'max-text-length': 12})
    calls.voice = 'model-default'
    if keep:
        config['text-to-speech']['voice'] = 'pipeline'
    first, middle, last = clip(1, 30), Plain(text='between'), clip(3)
    query.message_chain = MessageChain([first, middle, last])
    result = await asr.process(query, 'SpeechRecognitionStage')
    assert result.result_type == ResultType.CONTINUE
    assert calls.recordings == [(wav(1), 'audio/wav'), (wav(3), 'audio/wav')]
    assert query.variables['voice_transcript'] == 'first\nlast'
    one, two = Plain(text='first'), Plain(text='last')
    assert list(query.message_chain) == ([first, one, middle, last, two] if keep else [one, middle, two])

    text = Plain(text='**Hello** [world](https://example.invalid)!')
    image = Image(url='https://example.invalid/image')
    query.resp_message_chain = [MessageChain([text, image])]
    result = await tts.process(query, 'TextToSpeechStage')
    assert result.result_type == ResultType.CONTINUE
    assert calls.replies == [
        ('Hello world!', {'voice': 'pipeline' if keep else 'model-default', 'response_format': 'mp3'})
    ]
    reply = list(query.resp_message_chain[-1])
    voice = reply[-1] if keep else reply[0]
    assert isinstance(voice, Voice)
    assert voice.base64 == 'data:audio/mpeg;base64,' + base64.b64encode(calls.audio).decode()
    assert reply == ([text, image, voice] if keep else [voice, image])


@pytest.mark.parametrize('policy', ['notify', 'ignore'])
@pytest.mark.parametrize('too_long', [False, True])
async def test_asr_failure_preserves_the_affected_recording(speech, policy, too_long):
    query, config, calls, asr, _ = speech
    config['speech-recognition']['on-failure'] = policy
    original = [clip(1), clip(2, 45 if too_long else 1), clip(3)]
    query.message_chain = MessageChain(original)
    result = await asr.process(query, 'SpeechRecognitionStage')
    heard = [audio for audio, _ in calls.recordings]
    assert (wav(2) in heard) is not too_long
    if policy == 'notify':
        assert result.result_type == ResultType.INTERRUPT
        assert result.user_notice == (
            'Voice message exceeds maximum duration.' if too_long else 'Voice transcription failed.'
        )
        assert list(query.message_chain) == original
        assert 'voice_transcript' not in query.variables
        assert wav(3) not in heard
    else:
        assert result.result_type == ResultType.CONTINUE
        assert query.variables['voice_transcript'] == 'first\nlast'
        assert list(query.message_chain) == [Plain(text='first'), original[1], Plain(text='last')]


@pytest.mark.parametrize('reason', ['disabled', 'text-input', 'too-long', 'streaming', 'tool-call'])
async def test_ineligible_stages_do_not_submit_audio_or_text(speech, reason):
    query, config, calls, asr, tts = speech
    options = config['text-to-speech']
    if reason == 'disabled':
        query.message_chain = MessageChain([clip(1)])
        config['speech-recognition']['enable'] = False
        options.update(enable=False, trigger='always')
    elif reason != 'text-input':
        options['trigger'] = 'always'
    if reason == 'too-long':
        options['max-text-length'] = 3
    elif reason == 'streaming':
        query.resp_messages = [MessageChunk(role='assistant', content='draft', is_final=False)]
    elif reason == 'tool-call':
        query.resp_messages = [
            MessageChunk(
                role='assistant',
                is_final=True,
                tool_calls=[{'type': 'function', 'id': 'call', 'function': {'name': 'lookup', 'arguments': '{}'}}],
            )
        ]
    original = list(query.message_chain)
    assert (await asr.process(query, 'SpeechRecognitionStage')).result_type == ResultType.CONTINUE
    assert list(query.message_chain) == original
    query.resp_message_chain = [MessageChain([Plain(text='draft')])]
    assert (await tts.process(query, 'TextToSpeechStage')).result_type == ResultType.CONTINUE
    assert list(query.resp_message_chain[-1]) == [Plain(text='draft')]
    assert not calls.recordings and not calls.replies


@pytest.mark.parametrize('policy', ['fallback', 'notify'])
async def test_synthesis_failure_preserves_text(speech, policy):
    query, config, calls, _, tts = speech
    calls.fail = True
    config['text-to-speech'].update({'trigger': 'always', 'on-failure': policy})
    query.resp_message_chain = [MessageChain([Plain(text='answer')])]
    result = await tts.process(query, 'TextToSpeechStage')
    assert result.result_type == ResultType.CONTINUE
    assert calls.replies == [('answer', {'response_format': 'mp3'})]
    assert list(query.resp_message_chain[-1]) == [Plain(text='answer')]
    if policy == 'notify':
        assert result.user_notice == 'Voice synthesis failed.'
    else:
        assert not result.user_notice


async def test_tts_streamed_wav_reports_playable_seconds(speech):
    query, config, calls, _, tts = speech
    config['text-to-speech']['trigger'] = 'always'
    sample = wav(1, samples=1600)
    unknown = b'\xff' * 4
    calls.audio = b'RIFF' + unknown + sample[8:40] + unknown + sample[44:] * 20
    query.resp_message_chain = [MessageChain([Plain(text='Hello')])]
    await tts.process(query, 'TextToSpeechStage')
    voice = query.resp_message_chain[-1][0]
    assert isinstance(voice, Voice)
    assert voice.length == 2
