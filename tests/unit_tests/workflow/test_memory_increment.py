"""Adding to a remembered number gives the sum a person expects."""

import pytest

from langbot.pkg.workflow.memory import apply_items


def add(values, amount):
    return apply_items(values, [{'key': 'total', 'op': 'increment', 'value': amount}])['total']


@pytest.mark.parametrize(
    ('amounts', 'expected'),
    [
        (['0.1', '0.2'], 0.3),
        (['19.9', '5.2'], 25.1),
        (['0.1'] * 10, 1),
        (['1,250', '49.5'], 1299.5),
        ([1, '2', 3.0], 6),
        (['10', '-2.5'], 7.5),
    ],
)
def test_a_total_has_no_float_noise(amounts, expected):
    values = {}
    for amount in amounts:
        total = add(values, amount)

    assert (total, values) == (expected, {'total': expected})
    assert type(total) is type(expected)


def test_a_total_that_was_stored_with_noise_is_cleaned_up():
    assert add({'total': 25.099999999999998}, '1') == 26.1


@pytest.mark.parametrize('amount', ['lots', '', None])
def test_what_is_not_a_number_is_refused(amount):
    values = {'total': 5}
    with pytest.raises(ValueError, match='is not a number'):
        add(values, amount)
    assert values == {'total': 5}
