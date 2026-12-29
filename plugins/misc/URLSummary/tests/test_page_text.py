"""The title and the text taken from a page must read like the page itself."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import main as main_mod  # noqa: E402


def test_breaks_and_table_cells_keep_words_separate(monkeypatch: pytest.MonkeyPatch) -> None:
    markup = '<p>First<br>Second<br/>Third</p><table><tr><th>Item</th><th>Price</th></tr><tr><td>A</td><td>12</td></tr></table>'
    _, text = _extract(monkeypatch, markup)
    assert text.splitlines() == ['First', 'Second', 'Third', 'Item\tPrice', 'A\t12']


def _extract(monkeypatch: pytest.MonkeyPatch, markup: str) -> tuple[str, str]:
    document = SimpleNamespace(status_code=200, content_type='text/html', text=markup)
    monkeypatch.setattr(main_mod.safe_fetch, 'fetch_document', lambda *args, **kwargs: document)
    return main_mod._fetch_and_extract('https://example.com/', 1000)


@pytest.mark.parametrize(
    ('markup', 'expected'),
    [
        ('Q&amp;A: what&#39;s new', "Q&A: what's new"),
        ('Caf&eacute; &quot;Zero&quot; &#8211; Home', 'Caf\u00e9 "Zero" \u2013 Home'),
        ('\n      Release notes\n      | Example\n    ', 'Release notes | Example'),
        ('&amp;lt;b&amp;gt;', '&lt;b&gt;'),
        ('Plain title', 'Plain title'),
    ],
)
def test_title_is_decoded_and_kept_on_one_line(monkeypatch: pytest.MonkeyPatch, markup: str, expected: str) -> None:
    title, _ = _extract(monkeypatch, f'<html><head><title>{markup}</title></head><body>x</body></html>')
    assert title == expected


@pytest.mark.parametrize(
    'chrome',
    [
        '<header><nav><a>Home</a></nav><a>Sign in</a></header>',
        '<nav><script>track()</script><a>Home</a> <a>Sign in</a></nav>',
        '<footer><style>a{}</style><p>Sign in</p><nav>Home</nav> Cookies: Sign in</footer>',
        '<header><header>Home</header>Sign in</header>',
        '<header><nav>Home</header>',
        '</nav></header>',
    ],
)
def test_nested_page_chrome_does_not_leak(monkeypatch: pytest.MonkeyPatch, chrome: str) -> None:
    _, text = _extract(monkeypatch, f'<html><body>{chrome}<p>Article text</p></body></html>')
    assert text == 'Article text'
