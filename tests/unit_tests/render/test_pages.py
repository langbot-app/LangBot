from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.application import render_operations as renderer


@pytest.mark.parametrize('html', [False, True])
async def test_message_reduces_scale_then_reflows_without_losing_content(monkeypatch, html):
    monkeypatch.setattr(renderer, 'connection', AsyncMock(return_value=(object(), None)))
    calls = []

    async def screenshot(endpoint, document, width, fmt, *, dsf):
        calls.append((document, dsf))
        if len(document) > 2:
            raise renderer.RenderError('too_large', 413)
        return document.encode(), width, 20

    monkeypatch.setattr(renderer, 'request', screenshot)
    text = 'abcd'
    payload = (
        renderer.Html(html=text, template='{{ content }}')
        if html
        else renderer.Text(text=text, template='{{ content }}')
    )
    pages = await renderer.pictures(None, None, text, payload, html=html, message=True)
    assert calls == [('abcd', 2), ('abcd', 1), ('ab', 1), ('cd', 1)]
    assert b''.join(page[0] for page in pages) == text.encode()
