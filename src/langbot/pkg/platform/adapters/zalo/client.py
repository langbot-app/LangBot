"""Zalo Bot API. Both regular bots and QR-provisioned private bots use this API."""

from urllib.parse import quote

import aiohttp

from langbot.pkg.utils import httpclient

from .types import POLL_SECONDS


class ZaloError(RuntimeError):
    def __init__(self, method: str, code: int):
        self.code = code
        super().__init__(f'Zalo {method} ({code})')


class ZaloClient:
    def __init__(self, token: str):
        if not token:
            raise ValueError('Missing Zalo bot token')
        self._url = 'https://bot-api.zaloplatforms.com/bot' + quote(token, safe=':')
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    async def close(self):
        self._closed = True
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def call(self, method: str, **params) -> dict:
        # Long polls must not occupy the shared Cloud HTTP connection pool.
        if self._closed:
            raise ZaloError(method, 410)
        if self._session is None:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=httpclient.client_ssl_context(), limit=4),
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        polling = method == 'getUpdates'
        timeout = aiohttp.ClientTimeout(total=POLL_SECONDS + 10 if polling else 20, sock_connect=10)
        status = 0
        try:
            async with self._session.post(
                f'{self._url}/{method}', json=params, timeout=timeout, allow_redirects=False
            ) as response:
                status = response.status
                if polling and status == 408:
                    return {}
                data = await httpclient.read_json_limited(response, max_bytes=1024 * 1024)
        except TimeoutError:
            raise ZaloError(method, 408) from None
        except (aiohttp.ClientError, ValueError):
            # The request URL contains the token. Never forward transport exceptions.
            raise ZaloError(method, status) from None
        if not isinstance(data, dict):
            raise ZaloError(method, status)
        if status != 200 or data.get('ok') is not True:
            code = data.get('error_code')
            if polling and str(code) == '408':
                return {}
            raise ZaloError(method, code if isinstance(code, int) and code else status)
        result = data.get('result')
        return result if isinstance(result, dict) else {}
