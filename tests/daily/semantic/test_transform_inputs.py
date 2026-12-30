"""A literal answer should survive validation just as a typed template result does."""

from types import SimpleNamespace

from hypothesis import example, given, strategies as st
import pytest

from tests.daily.semantic import semantic_examples
from tests.unit_tests.workflow.test_loops_tables import node, run

pytestmark = pytest.mark.daily_semantic


@pytest.mark.contract('semantic_transform_inputs')
@semantic_examples
@given(
    value=st.one_of(st.booleans(), st.integers(-1000, 1000), st.sampled_from([0.0, '0', 'false'])),
    fallback=st.text(alphabet='abcd未填写', min_size=1, max_size=8),
)
@example(value=False, fallback='未填写')
@example(value=0, fallback='none')
async def test_default_transform_preserves_literal_and_referenced_answers(value, fallback):
    # The same survey answer can be entered as a literal or read from the previous step.
    graph = {
        'nodes': [
            node('start', 'start'),
            node('literal', 'transform', mode='default', input=value, fallback=fallback),
            node('reference', 'transform', mode='default', input='{{ literal.value }}', fallback=fallback),
            node('out', 'reply', text='Answer: {{ reference.value }}'),
        ],
        'edges': [
            {'from': 'start', 'to': 'literal'},
            {'from': 'literal', 'to': 'reference'},
            {'from': 'reference', 'to': 'out'},
        ],
    }
    delivered = []

    async def reply(action, payload, message):
        assert action == 'reply_message'
        delivered.append(payload['message_chain'][0]['text'])
        return {}

    steps, error = await run(graph, runtime=SimpleNamespace(api=reply))
    assert error is None
    for step in steps[1:3]:
        actual = step['outputs']['value']
        assert type(actual) is type(value) and actual == value
    expected = str(value).lower() if isinstance(value, bool) else str(value)
    assert delivered == [f'Answer: {expected}']
