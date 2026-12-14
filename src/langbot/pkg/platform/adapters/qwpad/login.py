"""Short-lived QWPad employee sign-in sessions for robot configuration."""

from __future__ import annotations

import asyncio
import base64
import binascii
from dataclasses import dataclass, field
import hmac
import ipaddress
import json
import re
import secrets
import time
from typing import TYPE_CHECKING

from langbot.pkg.platform.credential_setup import _AdapterSessionScope

from .client import QWPadAuthError, QWPadClient, QWPadError, QWPadTemporaryError, account_status

if TYPE_CHECKING:
    from langbot.pkg.api.context import RequestContext

MAX_BYTES = 1024 * 1024
SESSION_TTL = 10 * 60
VALID_TOKEN = re.compile(r'wxa_[A-Za-z0-9_-]{8,256}')
START_PATHS = {'pad': '/token/login/start', 'mac': '/token/login/mac'}
TERMINAL = frozenset({'online', 'expired', 'failed'})
ACTIONS = frozenset({'start', 'status', 'verify', 'secondary', 'cancel', 'account'})
PROXY_HOSTNAME = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', re.IGNORECASE | re.ASCII)


class LoginError(RuntimeError):
    def __init__(self, message: str, code: str = 'login_error'):
        super().__init__(message)
        self.code = code


class Uncertain(LoginError):
    def __init__(self, message: str, http_status: int | None = None):
        super().__init__(message, 'upstream_pending')
        self.http_status = http_status


def employee_token(value: object) -> str:
    if not isinstance(value, str) or not VALID_TOKEN.fullmatch(value.strip()):
        raise LoginError('请填写 wxa_ 开头的员工业务令牌。', 'invalid_token')
    return value.strip()


def bound_account(data: dict, http_status: int | None) -> dict:
    bound = data.get('status') == 'enabled'
    account = data.get('account')
    if not bound or not isinstance(account, dict):
        account = {}
    name = account.get('nickname') or (data.get('nickname') if bound else None)
    company = data.get('corpName') if bound else None
    alias = account.get('alias')
    return {
        'status': 'unknown',
        'bound': bound,
        'user_id': '',
        'name': name.strip()[:256] if isinstance(name, str) else '',
        'company': company.strip()[:256] if isinstance(company, str) else '',
        'alias': alias.strip()[:256] if isinstance(alias, str) else '',
        'upstream_http_status': http_status,
    }


def proxy_options(value: object) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise LoginError('请检查代理配置。', 'invalid_proxy')
    protocol = value.get('type')
    address = value.get('host')
    port = value.get('port')
    username = value.get('username', '')
    password = value.get('password', '')
    if protocol not in ('http', 'socks5') or type(port) is not int or not 1 <= port <= 65535:
        raise LoginError('请选择 HTTP 或 SOCKS5，并填写 1–65535 的代理端口。', 'invalid_proxy')
    if not isinstance(address, str) or not address.strip() or len(address) > 253:
        raise LoginError('请填写代理地址。', 'invalid_proxy')
    address = address.strip()
    try:
        ipaddress.ip_address(address)
    except ValueError:
        if not all(PROXY_HOSTNAME.fullmatch(label) for label in address.rstrip('.').split('.')):
            raise LoginError('代理地址请填写 IP 或主机名。', 'invalid_proxy') from None
    if address == '127.0.0.1':
        raise LoginError('QWPad 将 127.0.0.1 视为直连。如需直连，请选择「直连」。', 'invalid_proxy')
    if not all(isinstance(item, str) and len(item) <= 512 for item in (username, password)):
        raise LoginError('请检查代理用户名和密码。', 'invalid_proxy')
    username = username.strip()
    if password and not username:
        raise LoginError('填写代理密码时，请同时填写用户名。', 'invalid_proxy')
    data = {'proxyType': protocol, 'ip': address, 'port': port}
    if username:
        data.update(userName=username, passward=password)
    return data


def qr_image(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > MAX_BYTES:
        return None
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return None
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return f'data:image/png;base64,{value}'
    if data.startswith(b'\xff\xd8\xff'):
        return f'data:image/jpeg;base64,{value}'
    return None


def stage(data: dict) -> str:
    status = data.get('status')
    login_stage = data.get('loginStage')
    qr_status = data.get('loginQrcodeStatus')
    if login_stage == 'expired' or status == 'expired':
        return 'expired'
    if login_stage == 'failed' or status == 'failed' or type(qr_status) is int and 3 <= qr_status <= 9:
        return 'failed'
    if (
        login_stage == 'verification_required'
        or status == 'verification_required'
        or data.get('verificationRequired') is True
        or qr_status == 10
    ):
        return 'verification'
    if status == 'enabled' or data.get('bindingPending') is True or login_stage == 'binding' or qr_status == 2:
        return 'binding'
    if login_stage == 'waiting_confirm' or qr_status == 1:
        return 'confirmation'
    if login_stage == 'waiting_scan' or status == 'waiting_scan':
        return 'scan'
    return 'pending'


@dataclass
class Attempt:
    scope: _AdapterSessionScope
    device: str
    token: str = field(repr=False)
    network_fingerprint: bytes = field(repr=False)
    state: str = 'pending'
    qr: str | None = field(default=None, repr=False)
    verification_qr: str | None = field(default=None, repr=False)
    account: dict | None = field(default=None, repr=False)
    deadline: float = field(default_factory=lambda: time.monotonic() + SESSION_TTL)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    last_verify: float | None = None

    def public(self, handle: str) -> dict:
        return {
            'session': handle,
            'status': self.state,
            'qr': self.qr,
            'verification_qr': self.verification_qr,
            'account': self.account,
        }


class QWPadLogin:
    def __init__(self):
        self._attempts: dict[str, Attempt] = {}
        self._fingerprint_key = secrets.token_bytes(32)

    @staticmethod
    async def _request(path: str, token: str, body: dict | None = None) -> dict:
        try:
            return await QWPadClient(token).request(path, body=body or {}, timeout=12)
        except QWPadAuthError:
            raise LoginError('QWPad 拒绝了员工业务令牌。', 'token_rejected') from None
        except QWPadTemporaryError as error:
            raise Uncertain('QWPad 暂未确认请求结果。', error.http_status) from None
        except QWPadError:
            raise LoginError('QWPad 未接受请求。请检查账号及手机提示后重试。') from None

    async def _account(self, token: str, binding: dict | None = None) -> dict:
        try:
            return account_status(await self._request('/user/getLoginStatus', token))
        except Uncertain as error:
            if binding is None:
                try:
                    binding = await self._request('/token/login/status', token)
                except LoginError as fallback:
                    if fallback.code == 'token_rejected':
                        raise
                    binding = {}
            return bound_account(binding, error.http_status)

    async def _apply(self, attempt: Attempt, data: dict):
        state = stage(data)
        if data.get('status') == 'enabled':
            attempt.account = await self._account(attempt.token, data)
            if attempt.account['status'] == 'online':
                state = 'online'
        attempt.state = state
        if state in ('scan', 'pending'):
            attempt.qr = qr_image(data.get('loginQrcodeBase64Data')) or attempt.qr
        else:
            attempt.qr = None
        if state != 'verification':
            attempt.verification_qr = None

    async def _begin(self, scope: _AdapterSessionScope, body: dict) -> dict:
        token = employee_token(body.get('token'))
        device = body.get('device', 'pad')
        if not isinstance(device, str) or device not in START_PATHS:
            raise LoginError('请选择 Pad 或 Mac。')
        options = proxy_options(body.get('proxy'))
        fingerprint = hmac.digest(self._fingerprint_key, json.dumps(options, sort_keys=True).encode(), 'sha256')
        for handle, attempt in self._attempts.items():
            if attempt.scope == scope and hmac.compare_digest(attempt.token, token):
                async with attempt.lock:
                    if self._attempts.get(handle) is not attempt:
                        raise LoginError('当前扫码会话已结束，请重新开始。', 'session_ended')
                    if attempt.device != device or not hmac.compare_digest(attempt.network_fingerprint, fingerprint):
                        raise LoginError('已有扫码会话，请关闭原会话后再更改登录网络。', 'login_in_progress')
                    return attempt.public(handle)
        if len(self._attempts) >= 64:
            raise LoginError('扫码会话已满，请稍后再试。', 'capacity')
        handle = secrets.token_urlsafe(32)
        attempt = Attempt(scope=scope, device=device, token=token, network_fingerprint=fingerprint)
        self._attempts[handle] = attempt
        asyncio.get_running_loop().call_later(SESSION_TTL, self._attempts.pop, handle, None)
        async with attempt.lock:
            try:
                existing = await self._request('/token/login/status', attempt.token)
                if existing.get('status') == 'enabled':
                    attempt.account = await self._account(attempt.token, existing)
                    if attempt.account['status'] != 'offline':
                        attempt.state = 'online' if attempt.account['status'] == 'online' else 'binding'
                        return attempt.public(handle)
                    attempt.account = None
                try:
                    data = await self._request(START_PATHS[device], attempt.token, options)
                    await self._apply(attempt, data)
                except Uncertain:
                    # A timeout while starting can leave a login in progress.
                    attempt.state = 'pending'
            except LoginError:
                self._attempts.pop(handle, None)
                raise
            return attempt.public(handle)

    async def _operate(self, endpoint: str, scope: _AdapterSessionScope, body: dict) -> dict:
        handle = body.get('session')
        attempt = self._attempts.get(handle) if isinstance(handle, str) else None
        if not attempt or attempt.scope != scope or time.monotonic() >= attempt.deadline:
            raise LoginError('当前扫码会话已结束，请重新开始。', 'session_ended')
        async with attempt.lock:
            if self._attempts.get(handle) is not attempt:
                raise LoginError('当前扫码会话已结束，请重新开始。', 'session_ended')
            if endpoint == '/cancel':
                self._attempts.pop(handle, None)
                return {'status': 'cancelled'}
            if attempt.state in TERMINAL:
                return attempt.public(handle)
            if endpoint == '/status':
                await self._apply(attempt, await self._request('/token/login/status', attempt.token))
            elif endpoint == '/verify':
                code = body.get('code')
                if not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code):
                    raise LoginError('请输入手机企微显示的 6 位验证码。')
                if attempt.state not in ('confirmation', 'verification'):
                    raise LoginError('请先扫码并在手机上进入验证码提示。')
                now = time.monotonic()
                if attempt.last_verify is not None and now - attempt.last_verify < 3:
                    raise LoginError('验证码刚提交，请等待手机或 QWPad 返回状态。')
                attempt.last_verify = now
                await self._request('/token/login/verify', attempt.token, {'code': code})
                attempt.state = 'pending'
                attempt.qr = None
                attempt.verification_qr = None
            elif endpoint == '/secondary':
                if attempt.state != 'verification':
                    raise LoginError('当前会话还没有进入企微二次验证。')
                data = await self._request('/user/getSecondaryVerificationQrcode', attempt.token)
                attempt.verification_qr = qr_image(data.get('qrcodeBase64Data'))
                if not attempt.verification_qr:
                    raise LoginError('QWPad 暂无二次验证二维码，请查看手机企微提示。')
            return attempt.public(handle)

    async def execute(self, action: str, body: dict, request_context: RequestContext) -> dict:
        if action not in ACTIONS:
            raise LoginError('不支持的扫码操作。')
        if action == 'account':
            return await self._account(employee_token(body.get('token')))
        scope = _AdapterSessionScope.from_request_context(request_context)
        if action == 'start':
            return await self._begin(scope, body)
        return await self._operate('/' + action, scope, body)
