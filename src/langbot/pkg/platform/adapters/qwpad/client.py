"""Authenticated QWPad HTTPS transport."""

from urllib.parse import urlsplit

import aiohttp

from langbot.pkg.utils import httpclient

DEFAULT_API = 'https://api.qwpad.com'


class QWPadError(RuntimeError):
    """Public error that does not include upstream payloads or credentials."""


class QWPadAuthError(QWPadError):
    """The administrator needs to correct the configured business token."""


class QWPadTemporaryError(QWPadError):
    """QWPad did not return a definitive result."""

    def __init__(self, message: str, http_status: int | None = None):
        super().__init__(message)
        self.http_status = http_status


def decimal_id(value: object) -> str:
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and 0 < len(value) <= 20 and value.isascii() and value.isdecimal() and int(value):
        return value
    return ''


def account_status(data: dict) -> dict:
    """Project the fields needed to identify the account and verify presence."""
    user_id = decimal_id(data.get('userId'))
    online_status = data.get('userOnlineStatus')
    status = 'unknown'
    if type(data.get('errorCode')) is not int or data['errorCode'] != 0:
        return {'status': status, 'user_id': '', 'name': '', 'company': ''}
    if type(online_status) is int:
        if online_status != 2:
            status = 'offline'
        elif user_id:
            status = 'online'

    result = {'status': status, 'user_id': user_id}
    for key, source in (('name', 'nickname'), ('company', 'corpName')):
        value = data.get(source)
        result[key] = value.strip()[:256] if isinstance(value, str) and user_id else ''
    return result


class QWPadClient:
    def __init__(self, token: str, api_url: str = ''):
        if not token.startswith('wxa_') or any(char.isspace() for char in token):
            raise ValueError('Copy the employee business token (wxa_) from the QWPad console.')
        url = urlsplit(api_url.strip() or DEFAULT_API)
        if (
            url.scheme != 'https'
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.path not in ('', '/')
            or url.query
            or url.fragment
            or url.port == 0
        ):
            raise ValueError('QWPad API URL must be an HTTPS origin')
        self.api = f'https://{url.netloc}'
        self._token = token

    async def request(
        self, path: str, *, params: dict | None = None, body: dict | None = None, timeout: int = 40
    ) -> dict:
        try:
            async with httpclient.get_session().request(
                'GET' if params is not None else 'POST',
                self.api + path,
                params=params,
                json=body,
                headers={'Authorization': f'Bearer {self._token}', 'User-Agent': 'LangBot-QWPad/1.0'},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=timeout, connect=10),
            ) as response:
                if response.status in (401, 403):
                    raise QWPadAuthError('QWPad rejected the employee token')
                if response.status >= 500 or response.status in (408, 429):
                    raise QWPadTemporaryError(f'QWPad {path} returned HTTP {response.status}', response.status)
                if response.status != 200:
                    raise QWPadError(f'QWPad {path} returned HTTP {response.status}')
                value = await httpclient.read_json_limited(response)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise QWPadTemporaryError(f'QWPad {path} failed ({type(exc).__name__})') from None
        except ValueError as exc:
            raise QWPadError(f'QWPad {path} failed ({type(exc).__name__})') from None
        if not isinstance(value, dict):
            raise QWPadError('Invalid QWPad response')
        code = value.get('code')
        if code in (401, 401400, 401403):
            raise QWPadAuthError('QWPad rejected the employee token')
        if type(code) is not int or code != 0:
            raise QWPadError(f'QWPad {path} failed (code {code if type(code) is int else "unknown"})')
        if not isinstance(value.get('data'), dict):
            raise QWPadError('Missing QWPad response data')
        return value['data']

    async def account(self) -> str:
        account = account_status(await self.request('/user/getLoginStatus', body={}))
        return account['user_id'] if account['status'] == 'online' else ''

    async def contact_names(self, user_ids: list[str]) -> dict[str, str]:
        if not user_ids:
            return {}
        data = await self.request('/contact/batchGetUserinfo', body={'userIdList': user_ids}, timeout=3)
        contacts = data.get('contactList')
        if not isinstance(contacts, list):
            return {}
        requested = set(user_ids)
        names = {}
        for contact in contacts:
            if not isinstance(contact, dict):
                continue
            user_id = decimal_id(contact.get('userId'))
            if user_id not in requested:
                continue
            full_info = contact.get('fullUserInfo')
            for value in (
                contact.get('nickname'),
                contact.get('realName'),
                full_info.get('name') if isinstance(full_info, dict) else None,
            ):
                if isinstance(value, str) and (name := value.strip()) and name != user_id:
                    names[user_id] = name[:256]
                    break
        return names

    async def events(self, cursor: int) -> tuple[list[dict], int]:
        page = await self.request(
            '/events', params={'afterId': cursor, 'format': 'unified', 'waitSeconds': 25, 'limit': 100, 'type': 15000}
        )
        items = page.get('items')
        next_id = page.get('nextId')
        if not isinstance(items, list) or type(next_id) is not int or next_id < cursor:
            raise QWPadError('Invalid QWPad event page')
        if any(not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] > next_id for item in items):
            raise QWPadError('Invalid QWPad event cursor')
        return sorted(items, key=lambda item: item['id']), next_id
