"""Transfer attachment bytes rather than degrading attachments to text."""

import asyncio
import mimetypes
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import aiohttp

from langbot.pkg.utils import httpclient, image
from langbot.pkg.utils.outbound_url import assert_safe_local_media_path, assert_safe_outbound_url
from langbot_plugin.api.entities.builtin.platform import message as pm

MAX_MEDIA_BYTES = 20 * 1024 * 1024
_MAX_REDIRECT_HOPS = 5
MEDIA_TYPES = (pm.Image, pm.File, pm.Voice)
# Slack truncates longer text: https://docs.slack.dev/reference/methods/chat.postMessage/#truncating-content
MAX_TEXT_LENGTH = 40_000


async def download_media(url: str, token: str = '') -> tuple[bytes, str]:
    parsed = urlparse(url)
    if parsed.scheme not in {'http', 'https'}:
        raise ValueError('Slack media requires an HTTP(S) URL')
    # Never disclose a bot token to arbitrary media hosts or redirects.
    private = parsed.scheme == 'https' and parsed.hostname == 'files.slack.com'
    headers = {'Authorization': f'Bearer {token}'} if private and token else {}
    # Follow redirects manually so every hop is checked: a public URL that
    # redirects to an internal address would otherwise bypass the guard.
    current = assert_safe_outbound_url(url)
    for _hop in range(_MAX_REDIRECT_HOPS):
        async with httpclient.get_session().get(
            current,
            headers=headers,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get('Location')
                if not location:
                    raise ValueError('Slack media redirect had no Location')
                current = assert_safe_outbound_url(urljoin(current, location))
                # A redirect leaves the Slack domain: do not carry the token.
                headers = {}
                continue
            if response.status != 200:
                raise ValueError(f'Slack media download failed (HTTP {response.status})')
            data = await httpclient.read_limited(response, max_bytes=MAX_MEDIA_BYTES)
            return data, response.headers.get('Content-Type', 'application/octet-stream').split(';')[0]
    raise ValueError('Slack media download exceeded the redirect limit')


async def attachment_bytes(component, token: str = '') -> tuple[bytes, str]:
    name = getattr(component, 'name', '')
    mime = ''
    if component.base64:
        value = component.base64
        if value.startswith('data:'):
            header, value = value.split(',', 1)
            mime = header[5:].split(';')[0]
        data = await image.decode_base64_limited(value, max_bytes=MAX_MEDIA_BYTES)
    elif component.path:
        # A message component can carry an arbitrary path. Reading it blindly
        # would let a crafted component exfiltrate any file the process can read
        # to the chat platform, so confine it to the media roots.
        safe_path = assert_safe_local_media_path(component.path)
        path = Path(safe_path)

        def read():
            with path.open('rb') as stream:
                return stream.read(MAX_MEDIA_BYTES + 1)

        data = await asyncio.to_thread(read)
        name = name or path.name
    elif component.url:
        data, mime = await download_media(component.url, token)
        name = name or Path(unquote(urlparse(component.url).path)).name
    else:
        raise ValueError('Slack attachment has no base64, path or URL')
    if not data or len(data) > MAX_MEDIA_BYTES:
        raise ValueError('Slack attachment is empty or exceeds the 20 MiB limit')
    if not name:
        if isinstance(component, pm.Image) and not mime:
            mime = await asyncio.to_thread(_image_mime, data)
        name = 'attachment' + (mimetypes.guess_extension(mime) or '.bin')
    return data, name.replace('\\', '/').rsplit('/', 1)[-1]


def _image_mime(data: bytes) -> str:
    import io
    from PIL import Image

    with Image.open(io.BytesIO(data)) as picture:
        return Image.MIME.get(picture.format, 'application/octet-stream')


def _split_text(text: str) -> list[str]:
    """Split text that Slack would truncate, after a line break or a space if there is one nearby."""
    chunks = []
    while len(text) > MAX_TEXT_LENGTH:
        cut = MAX_TEXT_LENGTH
        for separator in '\n ':
            found = text.rfind(separator, MAX_TEXT_LENGTH // 2, MAX_TEXT_LENGTH)
            if found != -1:
                cut = found + 1
                break
        chunks.append(text[:cut])
        text = text[cut:]
    # Slack refuses a blank message, so do not send only the line breaks that are left.
    if text.strip() or not chunks:
        chunks.append(text)
    return chunks


async def send_chain(
    bot, target_type: str, target_id: str, chain: pm.MessageChain, thread_ts: str | None = None
) -> dict:
    from langbot.pkg.platform.adapters.slack.message_converter import SlackMessageConverter

    if target_type not in {'person', 'channel'}:
        raise ValueError(f'Unsupported Slack target type: {target_type}')
    thread_ts = next(
        (str(component.id) for component in chain if isinstance(component, pm.Quote) and component.id), thread_ts
    )
    responses = []
    pending = []
    channel = None

    async def resolve_channel():
        nonlocal channel
        if channel is None:
            if target_type == 'person' and not target_id.startswith('D'):
                opened = await bot.client.conversations_open(users=[target_id])
                channel = opened['channel']['id']
            else:
                channel = target_id
        return channel

    async def flush():
        if not pending:
            return
        text = await SlackMessageConverter.yiri2target(pm.MessageChain(list(pending)))
        pending.clear()
        for part in _split_text(text) if text else ():
            if thread_ts:
                response = await bot.client.chat_postMessage(
                    channel=await resolve_channel(), text=part, thread_ts=thread_ts
                )
                responses.append(response.data if hasattr(response, 'data') else response)
            else:
                method = bot.send_message_to_one if target_type == 'person' else bot.send_message_to_channel
                responses.append(await method(part, target_id))

    for component in chain:
        if isinstance(component, MEDIA_TYPES):
            data, filename = await attachment_bytes(component, bot.bot_token)
            await flush()
            response = await bot.client.files_upload_v2(
                channel=await resolve_channel(),
                file=data,
                filename=filename,
                title=filename,
                **({'thread_ts': thread_ts} if thread_ts else {}),
            )
            if not response.get('ok'):
                raise RuntimeError(f'Slack file upload failed: {response.get("error", "unknown_error")}')
            responses.append(response.data if hasattr(response, 'data') else response)
        elif isinstance(component, pm.Forward):
            await flush()
            for node in component.node_list:
                if node.message_chain:
                    responses.append(await send_chain(bot, target_type, target_id, node.message_chain, thread_ts))
        else:
            pending.append(component)
    await flush()
    return {'target_type': target_type, 'target_id': target_id, 'responses': responses}
