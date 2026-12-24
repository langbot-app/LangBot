from __future__ import annotations

import pytest

from langbot.pkg.plugin.github import validate_github_release_asset_url

BASE = 'https://github.com/langbot-app/demo-plugin/releases/download'


def _validate(url: str, release_tag: str = 'v1.0.0') -> str:
    return validate_github_release_asset_url(url, owner='langbot-app', repo='demo-plugin', release_tag=release_tag)


@pytest.mark.parametrize(
    'url',
    [
        f'{BASE}/v1.0.0/demo.lbpkg',
        # GitHub owner and repository names are case-insensitive.
        'https://github.com/LangBot-App/Demo-Plugin/releases/download/v1.0.0/demo.lbpkg',
    ],
)
def test_release_asset_urls_are_accepted(url):
    assert _validate(url) == url


def test_tags_with_slashes_are_accepted():
    url = f'{BASE}/release/v1/demo.lbpkg'
    assert _validate(url, release_tag='release/v1') == url


@pytest.mark.parametrize(
    'url',
    [
        f'{BASE}/v1.0.0/../../../../attacker/evil/releases/download/v1/malicious.lbpkg',
        f'{BASE}/v1.0.0/%2E%2E/%2E%2E/%2E%2E/%2E%2E/attacker/evil/releases/download/v1/malicious.lbpkg',
        f'{BASE}/v1.0.0/./demo.lbpkg',
        f'{BASE}/v1.0.0/nested/demo.lbpkg',
        f'{BASE}/v1.0.0/nested%2Fdemo.lbpkg',
        f'{BASE}/v1.0.0x/demo.lbpkg',
        # The tag is case-sensitive.
        f'{BASE}/V1.0.0/demo.lbpkg',
        'https://github.com/langbot-app/other-plugin/releases/download/v1.0.0/demo.lbpkg',
    ],
)
def test_urls_leaving_the_release_are_rejected(url):
    with pytest.raises(ValueError, match='does not match the requested GitHub release|identify a GitHub release asset'):
        _validate(url)


@pytest.mark.parametrize('url', [f'{BASE}/v1.0.0/', f'{BASE}/v1.0.0'])
def test_urls_without_an_asset_are_rejected(url):
    with pytest.raises(ValueError):
        _validate(url)
