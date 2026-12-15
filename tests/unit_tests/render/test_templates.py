from html.parser import HTMLParser

import pytest
from jinja2.exceptions import SecurityError

from langbot.pkg.render.templates import render_template

_MARKDOWN_TAGS = {'p', 'strong', 'blockquote', 'pre', 'code', 'h1', 'ul', 'li', 'a'}
_MARKDOWN_TAGS |= {'table', 'thead', 'tbody', 'tr', 'th', 'td'}


class _Markup(HTMLParser):
    """Collect what a browser would treat as markup rather than text."""

    def __init__(self):
        super().__init__()
        self.tags, self.attributes, self.other = set(), set(), []

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        self.attributes.update(name for name, _ in attrs)

    def handle_comment(self, data):
        self.other.append(data)

    handle_decl = handle_pi = unknown_decl = handle_comment


def test_text_card_renders_markdown_not_inline_html():
    card = render_template('**hello** <script>')
    assert '<strong>hello</strong>' in card
    assert '&lt;script&gt;' in card


def test_text_card_escapes_code_once():
    card = render_template(
        '```python\nif a < b and c > d:\n    print(x & y)\n```\n\nUse `a < b && c > d` here\n\n    x = a < b'
    )
    assert 'if a &lt; b and c &gt; d:\n    print(x &amp; y)' in card
    assert '<code>a &lt; b &amp;&amp; c &gt; d</code>' in card
    assert '<code>x = a &lt; b' in card
    assert '&amp;lt;' not in card and '&amp;gt;' not in card and '&amp;amp;' not in card


def test_text_card_renders_block_quotes():
    card = render_template('> quoted **line**\n\nafter 1 < 2 & 3 > 2')
    assert '<blockquote>\n<p>quoted <strong>line</strong></p>\n</blockquote>' in card
    assert '<p>after 1 &lt; 2 &amp; 3 &gt; 2</p>' in card


@pytest.mark.parametrize(
    'text',
    [
        '<script>alert(1)</script>',
        '<div onclick="x()">\ntext\n</div>',
        'text <img src=x onerror=alert(1)> more',
        '<svg/onload=alert(1)>',
        '<style>body{display:none}</style>',
        '</main><script>alert(1)</script>',
        '<!-- comment -->',
        '<?php echo 1 ?>',
        '<!DOCTYPE html>',
        '<![CDATA[ x ]]>',
        '**<b onmouseover=x>bold**',
        '# <script>heading</script>',
        '> <script>alert(1)</script>',
        '- <iframe src=//evil></iframe>',
        '| a |\n| - |\n| <script>x</script> |',
        '```"><script>alert(1)</script>\ncode\n```',
        '```{.py onload=x}\ncode\n```',
        '[a](http://x "<script>")',
        '<http://example.com/"onmouseover="alert(1)>',
    ],
)
def test_text_card_keeps_raw_html_as_text(text):
    markup = _Markup()
    markup.feed(render_template(text, template='{{ content_html }}'))
    assert markup.tags <= _MARKDOWN_TAGS
    assert markup.attributes <= {'href', 'title', 'class'}
    assert not markup.other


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
