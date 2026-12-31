"""Synthetic GitHub responses for the catalog test's own Core process."""

import hashlib
import json
from pathlib import Path

import httpx


def _refs():
    oid = 'a' * 40
    lines = (f'{oid} HEAD\0symref=HEAD:refs/heads/main\n', f'{oid} refs/heads/main\n', f'{oid} refs/tags/v0.1.0\n')
    packets = ''.join(f'{len(line) + 4:04x}{line}' for line in lines)
    return ('001e# service=git-upload-pack\n0000' + packets + '0000').encode()


def _release():
    return {
        'id': 47,
        'tag_name': 'v0.1.0',
        'name': 'Parcel release',
        'published_at': '2026-01-01T00:00:00Z',
        'prerelease': False,
        'draft': False,
    }


def install():
    """Leave local transports intact and serve one fixed fixture repository entirely in memory."""
    local = httpx.AsyncHTTPTransport.handle_async_request
    root = Path.cwd()
    api = 'https://api.github.com/repos/fixture-desk/orders/releases'
    repo = 'https://github.com/fixture-desk/orders'
    endpoints = {
        api: 'releases',
        api + '/47': 'assets',
        api + '/assets/93': 'package',
        repo + '.git/info/refs?service=git-upload-pack': 'refs',
        'https://codeload.github.com/fixture-desk/orders/zip/main': 'skill',
    }

    async def handle(transport, request):
        if request.url.host in {'localhost', '127.0.0.1', '::1'}:
            return await local(transport, request)
        key = endpoints.get(str(request.url))
        if request.method != 'GET' or key is None:
            raise httpx.ConnectError('No catalog fixture for external request', request=request)
        with (root / 'catalog-events.txt').open('a') as stream:
            print(key, file=stream)
        mime = 'application/json'
        if key == 'refs':
            body, mime = _refs(), 'application/x-git-upload-pack-advertisement'
        elif key == 'skill':
            body, mime = (root / 'skill.zip').read_bytes(), 'application/zip'
        elif key == 'releases':
            body = json.dumps([_release()]).encode()
        else:
            package = (root / 'release.lbpkg').read_bytes()
            if key == 'package':
                body, mime = package, 'application/octet-stream'
            else:
                asset = {
                    'id': 93,
                    'name': 'orders.lbpkg',
                    'size': len(package),
                    'state': 'uploaded',
                    'browser_download_url': repo + '/releases/download/v0.1.0/orders.lbpkg',
                    'content_type': 'application/octet-stream',
                    'digest': 'sha256:' + hashlib.sha256(package).hexdigest(),
                }
                body = json.dumps({**_release(), 'assets': [asset]}).encode()
        return httpx.Response(
            200, headers={'Content-Length': str(len(body)), 'Content-Type': mime}, stream=httpx.ByteStream(body)
        )

    httpx.AsyncHTTPTransport.handle_async_request = handle
