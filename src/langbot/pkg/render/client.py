import asyncio
import os
from dataclasses import dataclass, field

import httpx

from ..utils.httpclient import httpx_response_limit_hooks
from ..utils.outbound_url import assert_safe_outbound_url


class RenderError(ValueError):
    def __init__(self, code='render_unavailable', status=503, message=None):
        super().__init__(message or code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Endpoint:
    url: str
    token: str = field(repr=False)
    space: bool = False
    validate_url: bool = False


def space_endpoint(ap, key: str) -> Endpoint:
    base = ap.instance_config.data.get('space', {}).get('models_gateway_api_url', 'https://api.langbot.cloud/v1')
    return Endpoint(base.rstrip('/') + '/tools/render', key, space=True)


def select_endpoint(ap, settings: dict, space_key: str) -> Endpoint:
    cloud = getattr(getattr(ap, 'deployment', None), 'mode', 'oss') == 'cloud'
    provider = settings.get('provider')
    if provider == 'custom' and settings.get('url'):
        return Endpoint(settings['url'].rstrip('/'), settings.get('token') or '', validate_url=cloud)
    if provider is None and not cloud:
        config = ap.instance_config.data.get('render', {})
        url = os.getenv('RENDER__URL') or config.get('url')
        if url:
            return Endpoint(url.rstrip('/'), config.get('token') or '')
    if provider in (None, 'space') and space_key:
        return space_endpoint(ap, space_key)
    raise RenderError()


async def request(endpoint: Endpoint, html: str, width: int, image_format: str, *, probe=False, dsf=2):
    health = probe and not endpoint.space
    url = endpoint.url if endpoint.space else endpoint.url + ('/healthz' if health else '/v1/render')
    if endpoint.validate_url:
        await asyncio.to_thread(assert_safe_outbound_url, url)
    headers = {'Authorization': f'Bearer {endpoint.token}'} if endpoint.token and not health else {}
    try:
        async with httpx.AsyncClient(
            timeout=35,
            follow_redirects=False,
            trust_env=False,
            event_hooks=httpx_response_limit_hooks(10 * 1024 * 1024),
        ) as client:
            if health:
                response = await client.get(url)
            else:
                response = await client.post(
                    url,
                    headers=headers,
                    json={'html': html, 'width': width, 'format': image_format, 'device_scale_factor': dsf},
                )
        if response.status_code == 402:
            raise RenderError('insufficient_credits', 402)
        if response.status_code == 413:
            max_height = 8_000_000 // (width * dsf**2)
            raise RenderError(
                'too_large',
                413,
                f'Render limit: 8,000,000 pixels; at width {width} CSS px and DSF {dsf}, maximum height is {max_height:,} CSS px.',
            )
        response.raise_for_status()
        if health:
            if response.json().get('status') != 'ok':
                raise RenderError()
            return None
        if response.headers.get('Content-Type', '').split(';')[0] != f'image/{image_format}':
            raise RenderError()
        return response.content, int(response.headers['X-Render-Width']), int(response.headers['X-Render-Height'])
    except RenderError:
        raise
    except httpx.ConnectError as exc:
        raise RenderError('render_connection_failed') from exc
    except (KeyError, ValueError, httpx.HTTPError) as exc:
        raise RenderError() from exc
