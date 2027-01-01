"""Join real Anthropic hints to Runner negotiation and the actual LiteLLM HTTP body."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.provider.modelmgr import reasoning
from langbot.pkg.provider.modelmgr.request_budget import MARKER
from langbot.pkg.provider.modelmgr.requesters.litellmchat import _LeasedHTTPHandler
from tests.unit_tests.provider.test_request_budget import _call, _host


@pytest.mark.asyncio
@pytest.mark.parametrize('reserve,expected', [(0, 4096), (2048, 2048)])
async def test_real_anthropic_floor_is_not_the_output_target(monkeypatch, reserve, expected):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / 'plugins/Runner/LocalAgent'))
    from pkg.context_pipeline import ContextBudget, candidate_budget_hints
    from pkg.request_presentation import CandidateToolPresentation

    model, adapter = _host('anthropic', 'claude-sonnet-4-5')
    model.model_entity.context_length = 8192
    model.model_entity.extra_args = {'max_tokens': 4096}
    hints = candidate_budget_hints(adapter.request_budget_hints(model), 'provider_default')
    assert hints['min_output_tokens'] == 1 and hints['max_output_tokens'] == 4096
    ctx = SimpleNamespace(config={'context-reserve-tokens': reserve}, resources=SimpleNamespace(skills=[]))
    budget = ContextBudget.from_context(ctx, {**hints, 'context_window_tokens': 8192})
    opts = {}
    presentation = CandidateToolPresentation(ctx, [], [], {'primary': hints}, set(), None, opts)
    compactor = SimpleNamespace(budget=budget, token_counter=SimpleNamespace(model_id='primary'))
    presentation._finish(compactor, input_tokens=40, spent=0)
    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                'id': 'msg',
                'type': 'message',
                'role': 'assistant',
                'model': model.model_entity.name,
                'content': [{'type': 'text', 'text': 'done'}],
                'stop_reason': 'end_turn',
                'usage': {'input_tokens': 40, 'output_tokens': 1},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with patch('litellm.token_counter', return_value=40):
            await _call(
                reasoning.model_with_reasoning_level(model, 'provider_default'),
                [Message(role='user', content='hello')],
                {'client': _LeasedHTTPHandler(client, 10), **opts['primary']['extra_args']},
            )
    assert len(bodies) == 1
    assert bodies[0]['max_tokens'] == expected
    assert 'thinking' not in bodies[0] and MARKER not in bodies[0]
