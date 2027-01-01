"""Empty speech results must not replace a recording or an answer."""

import logging
from types import SimpleNamespace

import pytest
from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain, Voice

from langbot.pkg.pipeline.entities import ResultType
from langbot.pkg.pipeline.speech.speech import SpeechRecognitionStage, TextToSpeechStage
from tests.factories import text_query

pytestmark = pytest.mark.asyncio


def speech_app(provider):
    async def resolve(context, model_id):
        return SimpleNamespace(execution_context=context, provider=provider, extra_args={})

    return SimpleNamespace(
        logger=logging.getLogger(__name__),
        model_mgr=SimpleNamespace(get_asr_model_by_uuid=resolve, get_tts_model_by_uuid=resolve),
    )


@pytest.mark.parametrize('policy', ['ignore', 'notify'])
async def test_blank_transcript_uses_the_per_recording_failure_policy(policy):
    query = text_query()
    first = Voice(base64='data:audio/wav;base64,YQ==')
    second = Voice(base64='data:audio/wav;base64,Yg==')
    query.message_chain = MessageChain([first, second])
    query.pipeline_config = {'speech': {'speech-recognition': {'enable': True, 'model': 'asr', 'on-failure': policy}}}
    audio = []

    async def transcribe(**request):
        audio.append(request['audio'])
        return 'first' if request['audio'] == b'a' else '  '

    stage = SpeechRecognitionStage(speech_app(SimpleNamespace(invoke_asr=transcribe)))
    result = await stage.process(query, 'SpeechRecognitionStage')
    assert audio == [b'a', b'b']
    if policy == 'notify':
        assert result.result_type == ResultType.INTERRUPT
        assert result.user_notice == 'Voice transcription failed.'
        assert list(query.message_chain) == [first, second]
        assert 'voice_transcript' not in query.variables
    else:
        assert result.result_type == ResultType.CONTINUE
        assert list(query.message_chain) == [Plain(text='first'), second]
        assert query.variables['voice_transcript'] == 'first'


@pytest.mark.parametrize('policy', ['fallback', 'notify'])
async def test_empty_audio_keeps_the_text_reply(policy):
    query = text_query()
    query.pipeline_config = {
        'speech': {
            'text-to-speech': {
                'enable': True,
                'model': 'tts',
                'on-failure': policy,
                'trigger': 'always',
                'output': 'voice-only',
            }
        }
    }
    query.resp_message_chain = [MessageChain([Plain(text='answer')])]
    texts = []

    async def synthesize(**request):
        texts.append(request['text'])
        return b'', 'audio/mpeg'

    stage = TextToSpeechStage(speech_app(SimpleNamespace(invoke_tts=synthesize)))
    result = await stage.process(query, 'TextToSpeechStage')
    assert texts == ['answer']
    assert result.result_type == ResultType.CONTINUE
    assert list(query.resp_message_chain[-1]) == [Plain(text='answer')]
    if policy == 'notify':
        assert result.user_notice == 'Voice synthesis failed.'
    else:
        assert not result.user_notice
