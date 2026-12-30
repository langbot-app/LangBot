import pytest

from langbot.pkg.workflow.interaction import form_fields


@pytest.mark.parametrize('options', ['红,绿,蓝', '红，绿，蓝', '红， 绿,蓝，'])
def test_form_choices_are_separated_by_either_comma(options):
    # The editor asks for "options, separated by commas" and Chinese input types the full-width one.
    [field] = form_fields([{'key': 'color', 'type': 'choice', 'options': options}])
    assert [option['value'] for option in field['options']] == ['红', '绿', '蓝']
