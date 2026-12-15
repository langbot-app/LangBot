import pytest
from jinja2.exceptions import SecurityError

from langbot.pkg.render.templates import render_template


def test_text_card_renders_markdown_not_inline_html():
    card = render_template('**hello** <script>')
    assert '<strong>hello</strong>' in card
    assert '&lt;script&gt;' in card


def test_html_shell_preserves_markup_without_evaluating_it():
    assert '<i>{{ test }}</i>' in render_template('<i>{{ test }}</i>', html=True)


def test_custom_context_escapes_values():
    assert (
        render_template(
            'hi', template='{{ sender_name }} {{ data.name }} {{ content }}', data={'name': '<team>'}, sender_name='Ada'
        )
        == 'Ada &lt;team&gt; hi'
    )


def test_sandbox_rejects_private_attribute():
    with pytest.raises(SecurityError):
        render_template('', template='{{ content.__class__ }}')
