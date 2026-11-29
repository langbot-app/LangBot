"""``!gh issues`` must still list issues when the newest items of the repository are pull requests.

GitHub's ``GET /repos/{repo}/issues`` returns pull requests as well. On
2026-11-29 the ten most recently updated open items of ``langbot-app/LangBot``
were all pull requests, while the repository had 82 open issues, so the command
answered "has no open issues".
"""

from __future__ import annotations

import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from main import ISSUES_MAX_PAGES, ISSUES_PAGE_SIZE, GitHubKitPlugin  # noqa: E402


def _pr(number: int) -> dict:
    return {
        'number': number,
        'title': f'pull {number}',
        'labels': [],
        'pull_request': {'url': f'https://api.github.com/repos/o/r/pulls/{number}'},
    }


def _issue(number: int) -> dict:
    return {'number': number, 'title': f'issue {number}', 'labels': [{'name': 'bug'}]}


def _plugin(pages: list[list[dict]], calls: list[dict]) -> GitHubKitPlugin:
    plugin = GitHubKitPlugin()
    plugin.get_config = lambda: {'language': 'en_US'}  # type: ignore[method-assign]

    async def fake_get(path, params=None, *, token=None):
        calls.append({'path': path, **(params or {})})
        page = (params or {}).get('page', 1)
        items = pages[page - 1] if page <= len(pages) else []
        return 200, items[: params.get('per_page', 30)], {}

    plugin._get = fake_get  # type: ignore[assignment]
    return plugin


async def test_issues_behind_a_page_of_pull_requests_are_listed() -> None:
    calls: list[dict] = []
    first = [_pr(n) for n in range(1000, 1000 + ISSUES_PAGE_SIZE)]
    second = [_pr(900), _issue(41), _issue(40), _pr(899), _issue(39)]
    out = await _plugin([first, second], calls).list_issues('o/r')
    assert 'has no' not in out
    assert '#41 issue 41 [bug]' in out
    assert '#40 issue 40 [bug]' in out
    assert '#39 issue 39 [bug]' in out
    assert 'pull' not in out
    assert [c['page'] for c in calls] == [1, 2]


async def test_ten_issues_on_the_first_page_need_one_request() -> None:
    calls: list[dict] = []
    first = [_issue(n) if n % 2 else _pr(n) for n in range(1, 2 * ISSUES_PAGE_SIZE, 1)][:ISSUES_PAGE_SIZE]
    out = await _plugin([first], calls).list_issues('o/r', 'closed')
    assert out.count('\n') == 10  # header plus ten issues
    assert len(calls) == 1
    assert calls[0]['state'] == 'closed'
    assert calls[0]['path'] == '/repos/o/r/issues'


async def test_reading_stops_at_the_last_page() -> None:
    calls: list[dict] = []
    out = await _plugin([[_issue(2), _pr(3), _issue(1)]], calls).list_issues('o/r')
    assert '#2 issue 2' in out and '#1 issue 1' in out
    assert len(calls) == 1


async def test_a_repository_with_only_pull_requests_still_has_no_issues() -> None:
    calls: list[dict] = []
    pages = [[_pr(n) for n in range(p * 100, p * 100 + ISSUES_PAGE_SIZE)] for p in range(ISSUES_MAX_PAGES + 3)]
    out = await _plugin(pages, calls).list_issues('o/r')
    assert out == 'o/r has no open issues.'
    assert len(calls) == ISSUES_MAX_PAGES


async def test_an_error_on_the_first_page_is_reported() -> None:
    plugin = GitHubKitPlugin()
    plugin.get_config = lambda: {'language': 'en_US'}  # type: ignore[method-assign]

    async def fake_get(path, params=None, *, token=None):
        return 404, {'message': 'Not Found'}, {}

    plugin._get = fake_get  # type: ignore[assignment]
    assert '404' in await plugin.list_issues('o/missing')


async def test_an_error_after_a_page_of_pull_requests_is_reported_not_hidden() -> None:
    plugin = GitHubKitPlugin()
    plugin.get_config = lambda: {'language': 'en_US'}  # type: ignore[method-assign]
    first = [_pr(n) for n in range(1000, 1000 + ISSUES_PAGE_SIZE)]

    async def fake_get(path, params=None, *, token=None):
        if params['page'] == 1:
            return 200, first, {}
        return 403, {'message': 'API rate limit exceeded'}, {}

    plugin._get = fake_get  # type: ignore[assignment]
    out = await plugin.list_issues('o/r')
    assert 'has no' not in out
    assert out == plugin.t('err.rate')


async def test_an_error_on_a_later_page_keeps_the_issues_already_found() -> None:
    plugin = GitHubKitPlugin()
    plugin.get_config = lambda: {'language': 'en_US'}  # type: ignore[method-assign]
    first = [_issue(n) if n % 10 == 0 else _pr(n) for n in range(1, 1 + ISSUES_PAGE_SIZE)]

    async def fake_get(path, params=None, *, token=None):
        if params['page'] == 1:
            return 200, first, {}
        return 502, 'Bad gateway', {}

    plugin._get = fake_get  # type: ignore[assignment]
    out = await plugin.list_issues('o/r')
    assert '#30 issue 30 [bug]' in out
    assert '#10 issue 10 [bug]' in out
