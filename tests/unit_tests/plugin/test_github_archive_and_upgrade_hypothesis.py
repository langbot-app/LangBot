import asyncio
from collections import Counter
import io
from unittest.mock import AsyncMock
from zipfile import BadZipFile, ZipFile

import httpx
from hypothesis import given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
import pytest

from langbot.pkg.plugin import marketplace_upgrade as mu
from langbot.pkg.plugin.github_archive import package_archive
from .test_github_branch import SHA, archive
from .test_marketplace_upgrade import make_ap, setting


def with_members(members):
    data = io.BytesIO(archive())
    with ZipFile(data, 'a') as out:
        for name, content in members:
            out.writestr(f'plugin-{SHA}/{name}', content)
    return data.getvalue()


@given(st.binary(max_size=64), st.text(alphabet='abcé日', min_size=1, max_size=10))
@scaled_settings(max_examples=8, deadline=None)
def test_nested_archive_is_packaged_verbatim(payload, name):
    nested = io.BytesIO()
    with ZipFile(nested, 'w') as out:
        out.writestr('inside.txt', payload)
    filename = f'{name}.zip'
    source = with_members([(f'sub/{filename}', nested.getvalue()), ('sibling.txt', b'other plugin')])
    with ZipFile(io.BytesIO(package_archive(source, SHA, 'sub'))) as package:
        assert set(package.namelist()) == {'manifest.yaml', filename}
        assert package.read(filename) == nested.getvalue()


def test_legacy_zip_filename_survives_packaging():
    # ZIP uses CP437 for names without the UTF-8 flag. Replace the ASCII
    # placeholder in both headers with the single byte for e-acute.
    source = with_members([('sub/cafX.txt', b'contents')]).replace(b'cafX.txt', b'caf\x82.txt')
    with ZipFile(io.BytesIO(package_archive(source, SHA, 'sub'))) as package:
        assert package.read('café.txt') == b'contents'


@pytest.mark.parametrize('name,link', [('sub/../sibling', False), ('sub/link', True)])
def test_unsafe_member_rejected_before_extraction(name, link, monkeypatch):
    monkeypatch.setattr(ZipFile, 'extract', lambda *args: pytest.fail('unsafe member reached extraction'))
    with pytest.raises(ValueError, match='Unsafe'):
        package_archive(archive(name, link=link), SHA, 'sub')


def test_oversized_member_rejected_before_extraction(monkeypatch):
    members = ZipFile.infolist

    def oversized(archive):
        entries = members(archive)
        entries[0].file_size = (128 << 20) + 1
        return entries

    monkeypatch.setattr(ZipFile, 'infolist', oversized)
    monkeypatch.setattr(ZipFile, 'extract', lambda *args: pytest.fail('oversized member reached extraction'))
    with pytest.raises(ValueError, match='limits'):
        package_archive(archive(), SHA, 'sub')


def test_empty_corrupt_and_manifestless_archives():
    empty = io.BytesIO()
    with ZipFile(empty, 'w'):
        pass
    with pytest.raises(ValueError, match='limits'):
        package_archive(empty.getvalue(), SHA, '')
    with pytest.raises(BadZipFile):
        package_archive(archive()[:-22], SHA, 'sub')
    with pytest.raises(ValueError, match='No manifest'):
        package_archive(archive('sub/readme.txt'), SHA, 'sub')


@pytest.mark.parametrize('malformed', [b'{"data":{"plugin":null}}', b'\xff'])
async def test_malformed_marketplace_record_does_not_hide_other_versions(monkeypatch, malformed):
    def respond(request):
        if request.url.path.endswith('/Bad'):
            return httpx.Response(200, content=malformed)
        return httpx.Response(200, json={'data': {'plugin': {'compatible_version': '2'}}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(mu.httpx, 'AsyncClient', lambda **kwargs: client)
    assert await mu.fetch_latest_versions('https://space.test', ['org/Bad', 'org/Good']) == {'org/Good': '2'}


async def test_sweep_isolates_concurrent_workspaces_and_retries_only_unfinished_installs(monkeypatch):
    installs = {ws: [setting(ws, name=name) for name in ('A', 'B')] for ws in ('one', 'two', 'three')}
    versions = {'langbot-team/A': '2', 'langbot-team/B': '2'}
    ap = make_ap(installs, plugins=versions, confirm=False)
    monkeypatch.setattr(mu, 'fetch_latest_versions', AsyncMock(return_value=versions))
    monkeypatch.setattr(mu.MarketplaceUpgradeSweep, 'RETRY_DELAYS_SECONDS', (0,))
    entered = asyncio.Queue()
    release = asyncio.Event()
    attempts = Counter()
    active = set()
    peak = 0
    failing = True

    async def upgrade(author, name):
        nonlocal peak
        ws = ap.plugin_connector.current.get()
        active.add(ws)
        peak = max(peak, len(active))
        entered.put_nowait(ws)
        try:
            await release.wait()
            assert ap.plugin_connector.current.get() == ws
            attempts[ws, name] += 1
            if failing and (ws, name) == ('one', 'A'):
                raise OSError('runtime unavailable')
            install = next(s for s in installs[ws] if s.plugin_name == name)
            install.install_info['plugin_version'] = '2'
        finally:
            active.remove(ws)

    monkeypatch.setattr(ap.plugin_connector, 'upgrade_plugin', upgrade)
    first = asyncio.create_task(mu.run_configured_sweep(ap))
    try:
        async with asyncio.timeout(5):
            assert await entered.get() != await entered.get()
    finally:
        release.set()
        first_summary = await first
    assert peak == 2
    assert first_summary == dict(workspaces=3, upgraded=5, failed=1, confirmed=0, up_to_date=0)
    assert attempts['one', 'A'] == 2
    first_attempts = attempts.copy()
    failing = False
    assert await mu.run_configured_sweep(ap) == dict(workspaces=3, upgraded=1, failed=0, confirmed=0, up_to_date=5)
    assert attempts == first_attempts + Counter({('one', 'A'): 1})
    assert await mu.run_configured_sweep(ap) == dict(workspaces=3, upgraded=0, failed=0, confirmed=0, up_to_date=6)
    assert attempts == first_attempts + Counter({('one', 'A'): 1})
