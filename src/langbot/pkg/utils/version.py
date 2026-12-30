from __future__ import annotations

import asyncio
import typing
import logging

import requests

from ..core import app
from . import constants, httpclient


class VersionManager:
    """Version manager"""

    ap: app.Application

    def __init__(self, ap: app.Application):
        self.ap = ap

    async def initialize(self):
        pass

    def get_current_version(self) -> str:
        return constants.semantic_version

    async def get_release_list(self) -> list:
        """Fetch release list from Space API (cached GitHub releases)."""
        try:
            rls_list_resp = await asyncio.to_thread(
                requests.get,
                'https://space.langbot.app/api/v1/dist/info/releases',
                proxies=self.ap.proxy_mgr.get_forward_proxies(),
                timeout=10,
            )
            rls_list_resp.raise_for_status()
            resp_json = await httpclient.parse_json_response(rls_list_resp)
            if resp_json.get('code') == 0 and isinstance(resp_json.get('data'), list):
                return resp_json['data']
            self.ap.logger.warning(f'Failed to fetch release list: unexpected response: {resp_json.get("msg", "")}')
            return []
        except Exception as e:
            self.ap.logger.warning(f'Failed to fetch release list: {e}')
        return []

    async def is_new_version_available(self) -> bool:
        """Check whether a newer version is available."""
        rls_list = await self.get_release_list()
        if not rls_list:
            return False

        current_tag = self.get_current_version()

        latest_tag_name = ''
        for rls in rls_list:
            latest_tag_name = rls.get('tag_name', '')
            break

        return self._is_newer(latest_tag_name, current_tag)

    def _is_newer(self, new_tag: str, old_tag: str) -> bool:
        """Check if new_tag is a newer version than old_tag.

        Compares the first three segments (major.minor.patch) only.
        Returns False if the major version differs (breaking change boundary).
        """

        def release(tag: str):
            if not isinstance(tag, str):
                return None
            parts = tag.removeprefix('v').split('.', 3)[:3]
            if len(parts) != 3 or not all(part.isdecimal() for part in parts):
                return None
            return tuple(map(int, parts))

        new, old = release(new_tag), release(old_tag)
        return new is not None and old is not None and new[0] == old[0] and new > old

    async def show_version_update(self) -> typing.Tuple[str, int]:
        try:
            if await self.is_new_version_available():
                return (
                    'New version available. Update guide: https://langbot.app/docs/en/deploy/update',
                    logging.INFO,
                )
        except Exception as e:
            return f'Error checking version update: {e}', logging.WARNING
