from datetime import datetime
from typing import Any
import time as clock

import markdown
from jinja2 import StrictUndefined
from markdown.extensions import Extension
from markupsafe import Markup
from ..utils.template_sandbox import StepEnvironment, bounded_items, compile_sandboxed

_ENV = StepEnvironment(autoescape=True, undefined=StrictUndefined)
_ENV.globals.clear()
_ENV.filters = {key: _ENV.filters[key] for key in ('default', 'length', 'escape')}
_ENV.filters['_bounded_items'] = bounded_items
_TEXT_CARD = """<!doctype html><meta charset="utf-8"><style>
body { margin: 0; padding: 24px; background: #f3f4f6; color: #1f2328;
  font: 17px/1.65 -apple-system, "Noto Sans CJK SC", "Noto Sans", sans-serif }
main { background: #fff; border-radius: 14px; padding: 22px 26px; overflow-wrap: anywhere;
  box-shadow: 0 1px 3px rgba(16, 24, 40, .08) }
main > :first-child { margin-top: 0 } main > :last-child { margin-bottom: 0 }
h1, h2, h3 { line-height: 1.3 }
pre { white-space: pre-wrap; background: #f6f8fa; border-radius: 8px; padding: 12px 14px; font-size: 14px }
code { font-family: ui-monospace, "Noto Sans Mono", monospace; font-size: .9em }
table { border-collapse: collapse } td, th { border: 1px solid #e5e7eb; padding: 6px 10px }
blockquote { margin: 0; padding-left: 12px; border-left: 3px solid #d0d7de; color: #57606a }
footer { margin-top: 10px; color: #8b949e; font-size: 13px; text-align: right }
</style><main>{{ content_html }}</main>{% if bot_name %}<footer>{{ bot_name }}</footer>{% endif %}"""
_HTML_SHELL = '<!doctype html><meta charset="utf-8"><main>{{ content_html }}</main>'


class _RawHtmlAsText(Extension):
    """Leave raw HTML in the text for Markdown to escape like any other text.

    Escaping the text before Markdown runs escapes code a second time and hides
    the ``>`` that starts a block quote.
    """

    def extendMarkdown(self, md):
        md.preprocessors.deregister('html_block')
        md.inlinePatterns.deregister('html')


def default_templates() -> dict[str, str]:
    """The built-in templates: the Markdown card for text, and the bare shell for HTML input."""
    return {'card': _TEXT_CARD, 'html': _HTML_SHELL}


def render_template(
    content: str,
    *,
    html: bool = False,
    template: str = '',
    data: dict[str, Any] | None = None,
    bot_name: str = '',
    sender_name: str = '',
) -> str:
    body = content if html else markdown.markdown(content, extensions=['tables', 'fenced_code', _RawHtmlAsText()])
    _, _, compiled = compile_sandboxed(template or (_HTML_SHELL if html else _TEXT_CARD), _ENV)
    chunks = compiled.generate(
        _render_budget=[10000, clock.monotonic() + 1],
        content=content,
        content_html=Markup(body),
        data=data or {},
        bot_name=bot_name,
        sender_name=sender_name,
        time=datetime.now().astimezone().isoformat(timespec='seconds'),
    )
    output = []
    size = 0
    for chunk in chunks:
        size += len(chunk.encode())
        if size > 2 * 1024 * 1024:
            from .client import RenderError

            raise RenderError('too_large', 413, 'Rendered HTML exceeds the 2 MiB document limit.')
        output.append(chunk)
    return ''.join(output)
