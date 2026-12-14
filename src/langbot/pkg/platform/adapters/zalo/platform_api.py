"""Only expose read-only bot identity, never polling or webhook management."""

from .client import ZaloClient


async def get_me(client: ZaloClient, params: dict) -> dict:
    return await client.call('getMe')


PLATFORM_API_MAP = {'get_me': get_me}
