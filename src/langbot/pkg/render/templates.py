from datetime import datetime
from html import escape
from typing import Any

import markdown
from jinja2 import StrictUndefined
from jinja2.sandbox import ImmutableSandboxedEnvironment
from markupsafe import Markup

_ENV = ImmutableSandboxedEnvironment(autoescape=True, undefined=StrictUndefined)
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
    return _ENV.from_string(template or (_HTML_SHELL if html else _TEXT_CARD)).render(
        content=content,
        content_html=Markup(body),
        data=data or {},
        bot_name=bot_name,
        sender_name=sender_name,
        time=datetime.now().astimezone().isoformat(timespec='seconds'),
    )
