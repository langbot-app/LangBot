"""Optional asynchronous replies through WeChat's customer service API."""

import re

import httpx

from .access_token import TOKEN_REJECTED_CODES, AccessToken

_IP_IN_ERRMSG = re.compile(r'(?:invalid ip|from ip:?)\s*([0-9A-Fa-f.:]+)')


def describe_errcode(errcode: int, errmsg: str = '') -> str:
    """Return an actionable explanation for credential/network-level WeChat errcodes."""
    if errcode in (40164, 61004):
        match = _IP_IN_ERRMSG.search(errmsg or '')
        ip = f' ({match.group(1).rstrip(",")})' if match else ''
        return (
            f"this server's egress IP{ip} is not in the Official Account IP whitelist; "
            'add it under WeChat Official Accounts Platform > Settings and Development > Basic Configuration'
        )
    if errcode in (40013, 40125, 41002, 41004):
        return 'the AppID or AppSecret is invalid; check the bot configuration'
    return ''


class CustomerServiceReplies:
    def __init__(self, appid: str, secret: str, base_url: str, access_token: AccessToken | None = None):
        self.base_url = base_url.rstrip('/')
        self.access_token = access_token or AccessToken(appid, secret, base_url)
        # errmsg of the last non-zero errcode, used only to build diagnostics.
        self.last_errmsg = ''

    async def send(self, user_id: str, content: str) -> int:
        # Retry only explicit token rejection, never an ambiguous network failure.
        async with httpx.AsyncClient(timeout=20) as client:
            for attempt in range(2):
                token, errcode = await self.access_token.get(client)
                if errcode:
                    self.last_errmsg = self.access_token.last_errmsg
                    return errcode
                response = await client.post(
                    f'{self.base_url}/cgi-bin/message/custom/send',
                    params={'access_token': token},
                    json={'touser': user_id, 'msgtype': 'text', 'text': {'content': content}},
                )
                if response.status_code != 200:
                    raise RuntimeError(f'OfficialAccount customer message HTTP {response.status_code}')
                data = response.json()
                code = int(data['errcode'])
                self.last_errmsg = str(data.get('errmsg') or '') if code else ''
                if code in TOKEN_REJECTED_CODES and attempt == 0:
                    self.access_token.invalidate()
                    continue
                return code
        raise RuntimeError('OfficialAccount token refresh failed')
