from __future__ import annotations

import os

from ..core import app


class ProxyManager:
    """代理管理器"""

    ap: app.Application

    forward_proxies: dict[str, str]

    def __init__(self, ap: app.Application):
        self.ap = ap

        self.forward_proxies = {}

    async def initialize(self):
        self.forward_proxies = {
            'http://': os.getenv('HTTP_PROXY') or os.getenv('http_proxy'),
            'https://': os.getenv('HTTPS_PROXY') or os.getenv('https_proxy'),
        }

        proxy_config = self.ap.instance_config.data.get('proxy', {})
        if not isinstance(proxy_config, dict):
            raise ValueError('proxy configuration must be an object')
        for config_key, proxy_key in (('http', 'http://'), ('https', 'https://')):
            value = proxy_config.get(config_key)
            if value and not isinstance(value, str):
                raise ValueError(f'proxy.{config_key} must be a string')
            if value:
                self.forward_proxies[proxy_key] = value

        # 设置到环境变量
        os.environ['HTTP_PROXY'] = self.forward_proxies['http://'] or ''
        os.environ['HTTPS_PROXY'] = self.forward_proxies['https://'] or ''

    def get_forward_proxies(self) -> dict:
        return self.forward_proxies.copy()
