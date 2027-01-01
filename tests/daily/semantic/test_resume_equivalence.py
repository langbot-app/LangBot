"""Submitting the same form with retries must not change its transcript or memory."""

import asyncio

from hypothesis import example, given, strategies as st
import pytest

from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_resume_history import OPERATOR, panel

pytestmark = pytest.mark.daily_semantic


async def _submit(client, total, amount, *, retry):
    first = await client.start(0, total)
    choice = first['question']['interaction_id']
    form = await client.answer(choice, action_id='go')
    current = form['question']['interaction_id']
    if retry:
        with pytest.raises(ValueError, match='no longer waiting'):
            await client.answer(choice, cancel=True)
        with pytest.raises(ValueError, match='number'):
            await client.answer(current, values={'amount': 'unknown'})
        # The accepted value and an abandoned edit can reach Core before the execution resumes.
        result, duplicate = await asyncio.gather(
            client.answer(current, values={'amount': f'{amount}.00'}),
            client.answer(current, values={'amount': amount + 1}),
            return_exceptions=True,
        )
        assert isinstance(duplicate, ValueError) and 'no longer waiting' in str(duplicate)
    else:
        result = await client.answer(current, values={'amount': amount})
    assert first['execution_uuid'] == form['execution_uuid'] == result['execution_uuid']
    stored = await client.service.get_execution(OPERATOR, client.key, result['execution_uuid'])
    assert stored['status'] == result['status'] == 'completed'
    return (
        [(event['role'], event['text']) for event in result['history']],
        result['replies'],
        result['memory'],
        [(s['node_id'], s['branch'], s['outputs']) for s in stored['steps'] if s['node_id'] != 'start'],
    )


@pytest.mark.contract('semantic_resume_equivalence')
@semantic_examples
@given(total=st.integers(0, 100), amount=st.integers(0, 999))
@example(total=3, amount=0)
async def test_deferred_edits_preserve_the_accepted_form_and_execution(total, amount):
    async with panel() as client:
        direct = await _submit(client, total, amount, retry=False)
        assert direct[1] == ['Go?', 'How many?', f'Saved {amount}']
        assert direct[2] == {'session': {'total': total + amount}}
        assert await _submit(client, total, amount, retry=True) == direct
