"""Zalo Mini App login protocol. Only the server receives the polling secret."""

from urllib.parse import urlsplit

import aiohttp

from langbot.pkg.utils import httpclient

TTL = 300


class LoginError(RuntimeError):
    pass


async def _request(endpoint: str, **params) -> dict:
    try:
        async with httpclient.get_session().get(
            f'https://bot.zaloplatforms.com/agent/{endpoint}',
            params=params,
            timeout=aiohttp.ClientTimeout(total=10),
            allow_redirects=False,
        ) as response:
            if response.status in (202, 498):
                return {'error_code': response.status}
            if response.status != 200:
                raise LoginError()
            data = await httpclient.read_json_limited(response, max_bytes=65536)
    except (TimeoutError, aiohttp.ClientError, ValueError):
        raise LoginError() from None
    if not isinstance(data, dict):
        raise LoginError()
    return data


async def start() -> tuple[str, str]:
    data = await _request('request-login')
    payload = data.get('result', data)
    if not isinstance(payload, dict):
        raise LoginError()
    url, secret = payload.get('loginUrl'), payload.get('zbsk')
    if not isinstance(url, str) or not isinstance(secret, str) or not secret:
        raise LoginError()
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.netloc != 'zalo.me':
        raise LoginError()
    return url, secret


async def poll(secret: str) -> dict:
    data = await _request('get-login-status', zbsk=secret)
    payload = data.get('result') or data
    if not isinstance(payload, dict):
        raise LoginError()
    code = data.get('error_code') or payload.get('code')
    if code == 498:
        return {'status': 'expired'}
    if code == 202 or (not code and payload.get('isLogin') is False):
        return {'status': 'waiting'}
    token = payload.get('botToken')
    if not code and payload.get('isLogin') is True and isinstance(token, str) and token.strip():
        return {'status': 'success', 'token': token.strip()}
    return {'status': 'error'}
