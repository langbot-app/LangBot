from datetime import datetime
from html import escape
from typing import Any
import time as clock

import markdown
from jinja2 import StrictUndefined
from markupsafe import Markup
from ..utils.template_sandbox import StepEnvironment, bounded_items, compile_sandboxed

_ENV = StepEnvironment(autoescape=True, undefined=StrictUndefined)
_ENV.globals.clear()
_ENV.filters = {key: _ENV.filters[key] for key in ('default', 'length', 'escape')}
_ENV.filters['_bounded_items'] = bounded_items
_TEXT_CARD = """<!doctype html><meta charset="utf-8"><style>
body { margin: 0; padding: 24px; color: #202124; font: 18px/1.6 sans-serif; overflow-wrap: anywhere }
pre { white-space: pre-wrap } table { border-collapse: collapse } td, th { padding: 4px 8px }
</style><main>{{ content_html }}</main>"""
_HTML_SHELL = '<!doctype html><meta charset="utf-8"><main>{{ content_html }}</main>'


def render_template(
    content: str,
    *,
    html: bool = False,
    template: str = '',
    data: dict[str, Any] | None = None,
    bot_name: str = '',
    sender_name: str = '',
) -> str:
    body = content if html else markdown.markdown(escape(content, quote=False), extensions=['tables', 'fenced_code'])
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
