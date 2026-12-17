from __future__ import annotations

import asyncio
import base64
import logging
import re
import time

import httpx

from langbot_plugin.api.definition.components.common.event_listener import EventListener
from langbot_plugin.api.entities import context, events
from langbot_plugin.api.entities.builtin.platform import message as platform_message

logger = logging.getLogger('XmasHat')

DEFAULT_BASE_URL = 'https://api.langbot.cloud/v1'
DEFAULT_MODEL = 'gemini-3.1-flash-image-preview'
DEFAULT_PROMPT = (
    'Edit this avatar image: put a cute red-and-white Santa Christmas hat on the head of the main '
    "character (person, animal or cartoon). Match the image's original art style, lighting and "
    "perspective. Keep the character's identity, face, colors, background and framing unchanged. "
    'Output only the edited image.'
)
DEFAULT_KEYWORDS = ['圣诞帽', '戴帽', '圣诞快乐']
# QQ returns a ~1.5 KB 40x40 placeholder when it has no avatar for an openid.
MIN_AVATAR_BYTES = 3000
DATA_URL_RE = re.compile(r'data:(image/[\w.+-]+);base64,([A-Za-z0-9+/=\s]+)')
HTTP_IMAGE_RE = re.compile(r"https?://[^\s)\"']+")

QQ_OFFICIAL_ADAPTERS = {'qqofficial', 'qqofficial-omni'}
ONEBOT_ADAPTERS = {'aiocqhttp', 'onebot-v11', 'onebot', 'napcat', 'llonebot', 'lagrange'}


class UserError(Exception):
    """A failure whose message is safe to show to the chat user."""


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = re.split(r'[,，\n]', value)
    return [str(v).strip() for v in value if str(v).strip()]


def _image_from_chain(chain: platform_message.MessageChain) -> str | None:
    """Return a data URL (or http URL) of the first image the user sent, if any."""
    for component in chain:
        if isinstance(component, platform_message.Image):
            b64 = component.base64 or ''
            if b64:
                return b64 if b64.startswith('data:') else f'data:image/jpeg;base64,{b64}'
            if component.url:
                return component.url
    return None


def _has_at(chain: platform_message.MessageChain) -> bool:
    return any(isinstance(c, platform_message.At) for c in chain)


def _extract_image(message: dict) -> str | None:
    """Find the generated image in an OpenAI-style assistant message.

    Gateways return it as a markdown data URL in ``content`` (New API / RunAPI),
    as ``image_url`` content parts, or in an OpenRouter-style ``images`` list.
    """
    for item in message.get('images') or []:
        url = (item.get('image_url') or {}).get('url') if isinstance(item, dict) else None
        if url:
            return url
    content = message.get('content')
    texts: list[str] = []
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get('type') == 'image_url':
                url = (part.get('image_url') or {}).get('url')
                if url:
                    return url
            if part.get('type') == 'text' and part.get('text'):
                texts.append(part['text'])
    elif isinstance(content, str):
        texts.append(content)
    for text in texts:
        m = DATA_URL_RE.search(text)
        if m:
            payload = re.sub(r'\s+', '', m.group(2))
            return f'data:{m.group(1)};base64,{payload}'
    for text in texts:
        m = HTTP_IMAGE_RE.search(text)
        if m:
            return m.group(0)
    return None


class XmasHatListener(EventListener):
    def __init__(self):
        super().__init__()
        # Process-wide guards only (no tenant config is stored here). Keys include the
        # bot UUID, which is unique per workspace bot.
        self._last_hit: dict[str, float] = {}
        self._inflight: set[str] = set()
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_size = 0

        @self.handler(events.GroupNormalMessageReceived)
        async def on_group(event_context: context.EventContext):
            await self._handle(event_context, is_group=True)

        @self.handler(events.PersonNormalMessageReceived)
        async def on_person(event_context: context.EventContext):
            await self._handle(event_context, is_group=False)

    # ------------------------------------------------------------------ trigger
    def _should_trigger(self, config: dict, event, is_group: bool, user_image: str | None) -> bool:
        text = (event.text_message or '').strip()
        keywords = _as_list(config.get('keywords', DEFAULT_KEYWORDS))
        if any(k in text for k in keywords):
            return True
        if is_group and str(event.launcher_id) in set(_as_list(config.get('always_groups'))):
            return True
        if is_group and config.get('trigger_on_bare_at', True) and not text and not user_image:
            return _has_at(event.message_chain)
        return False

    def _get_semaphore(self, size: int) -> asyncio.Semaphore:
        if self._semaphore is None or self._semaphore_size != size:
            self._semaphore = asyncio.Semaphore(size)
            self._semaphore_size = size
        return self._semaphore

    # ------------------------------------------------------------- group mode
    @staticmethod
    def _group_key(bot_uuid: str, group_id) -> str:
        return f'always_group:{bot_uuid}:{group_id}'

    async def _group_always_on(self, bot_uuid: str, group_id) -> bool:
        try:
            return (await self.plugin.get_plugin_storage(self._group_key(bot_uuid, group_id))) == b'1'
        except Exception:
            return False

    async def _toggle_group(self, event_context, config: dict, is_group: bool) -> bool:
        """Handle the enable/disable phrases. Returns True when the message was one."""
        if not is_group:
            return False
        text = (event_context.event.text_message or '').strip()
        on = str(config.get('enable_phrase') or '开启圣诞帽模式').strip()
        off = str(config.get('disable_phrase') or '关闭圣诞帽模式').strip()
        if text not in (on, off):
            return False
        event_context.prevent_default()
        event_context.prevent_postorder()
        bot_uuid = await event_context.get_bot_uuid()
        key = self._group_key(bot_uuid, event_context.event.launcher_id)
        if text == on:
            await self.plugin.set_plugin_storage(key, b'1')
            await self._reply_text(event_context, '🎄 本群已开启圣诞帽模式：@我 发任意消息，就给你的头像戴上圣诞帽！')
        else:
            try:
                await self.plugin.delete_plugin_storage(key)
            except Exception:
                pass
            await self._reply_text(event_context, '已关闭本群的圣诞帽模式，发「圣诞帽」仍可触发～')
        logger.info('group %s always-on=%s', event_context.event.launcher_id, text == on)
        return True

    # ------------------------------------------------------------------ handler
    async def _handle(self, event_context: context.EventContext, is_group: bool):
        event = event_context.event
        config = self.plugin.get_config()
        if await self._toggle_group(event_context, config, is_group):
            return
        user_image = _image_from_chain(event.message_chain)
        if not self._should_trigger(config, event, is_group, user_image):
            if not is_group or not await self._group_always_on(await event_context.get_bot_uuid(), event.launcher_id):
                return

        # From here on this plugin owns the message: the pipeline's agent stays quiet.
        event_context.prevent_default()
        event_context.prevent_postorder()

        bot_uuid = await event_context.get_bot_uuid()
        user_key = f'{bot_uuid}:{event.sender_id}'
        now = time.monotonic()
        cooldown = _int(config.get('cooldown_seconds'), 20)
        if user_key in self._inflight:
            await self._reply_text(event_context, '🎅 你的圣诞帽还在做，稍等一下～')
            return
        last = self._last_hit.get(user_key, 0.0)
        if now - last < cooldown:
            wait = int(cooldown - (now - last)) + 1
            await self._reply_text(event_context, f'⏳ 慢一点～ {wait} 秒后再来一顶')
            return
        self._last_hit[user_key] = now
        if len(self._last_hit) > 5000:
            cutoff = now - 3600
            self._last_hit = {k: v for k, v in self._last_hit.items() if v > cutoff}

        self._inflight.add(user_key)
        started = time.monotonic()
        try:
            waiting_text = str(config.get('waiting_text') or '').strip()
            if waiting_text:
                await self._reply_text(event_context, waiting_text)
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                source = user_image or await self._avatar_data_url(client, config, bot_uuid, event)
                sem = self._get_semaphore(max(1, _int(config.get('max_concurrency'), 8)))
                async with sem:
                    image = await self._generate(client, config, source)
            chain = [platform_message.Image(base64=image)]
            done_text = str(config.get('done_text') or '').strip()
            if done_text:
                chain.append(platform_message.Plain(text=done_text))
            await event_context.reply(platform_message.MessageChain(chain))
            logger.info('xmas hat sent sender=%s in %.1fs', event.sender_id, time.monotonic() - started)
        except UserError as e:
            self._last_hit.pop(user_key, None)
            await self._reply_text(event_context, str(e))
        except Exception:
            self._last_hit.pop(user_key, None)
            logger.exception('xmas hat failed sender=%s', event.sender_id)
            await self._reply_text(event_context, '😵 圣诞帽没戴上，稍后再试一次吧')
        finally:
            self._inflight.discard(user_key)

    async def _reply_text(self, event_context: context.EventContext, text: str):
        try:
            await event_context.reply(platform_message.MessageChain([platform_message.Plain(text=text)]))
        except Exception:
            logger.exception('reply failed')

    # ------------------------------------------------------------------ avatar
    async def _avatar_data_url(self, client: httpx.AsyncClient, config: dict, bot_uuid: str, event) -> str:
        adapter, appid = '', str(config.get('qq_appid') or '').strip()
        try:
            bot = await self.plugin.get_bot_info(bot_uuid)
            adapter = str(bot.get('adapter') or '')
            if not appid:
                appid = str((bot.get('adapter_config') or {}).get('appid') or '')
        except Exception:
            logger.warning('get_bot_info failed; falling back to config', exc_info=True)

        sender = str(event.sender_id)
        if adapter in QQ_OFFICIAL_ADAPTERS or (not adapter and appid):
            if not appid:
                raise UserError('机器人没配置 QQ AppID，暂时读不到头像，发一张图片给我也可以～')
            url = f'https://q.qlogo.cn/qqapp/{appid}/{sender}/640'
        elif adapter in ONEBOT_ADAPTERS or sender.isdigit():
            url = f'https://q1.qlogo.cn/g?b=qq&nk={sender}&s=640'
        else:
            raise UserError('这个平台读不到头像，直接发一张图片并 @我 就行～')

        resp = await client.get(url)
        if resp.status_code != 200 or len(resp.content) < MIN_AVATAR_BYTES:
            raise UserError('没拿到你的头像 😢 发一张图片并 @我 也可以～')
        mime = resp.headers.get('content-type', 'image/jpeg').split(';')[0] or 'image/jpeg'
        return f'data:{mime};base64,{base64.b64encode(resp.content).decode()}'

    # ------------------------------------------------------------------ model
    async def _generate(self, client: httpx.AsyncClient, config: dict, source: str) -> str:
        api_key = str(config.get('api_key') or '').strip()
        if not api_key:
            raise UserError('插件还没配置 API Key')
        base = str(config.get('api_base_url') or DEFAULT_BASE_URL).rstrip('/')
        model = str(config.get('model') or DEFAULT_MODEL)
        prompt = str(config.get('prompt') or DEFAULT_PROMPT)
        body = {
            'model': model,
            'messages': [
                {
                    'role': 'user',
                    'content': [
                        {'type': 'text', 'text': prompt},
                        {'type': 'image_url', 'image_url': {'url': source}},
                    ],
                }
            ],
        }
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                resp = await client.post(
                    f'{base}/chat/completions',
                    json=body,
                    headers={'Authorization': f'Bearer {api_key}'},
                    timeout=httpx.Timeout(150, connect=15),
                )
                if resp.status_code >= 400:
                    raise RuntimeError(f'model HTTP {resp.status_code}: {resp.text[:300]}')
                data = resp.json()
                message = (data.get('choices') or [{}])[0].get('message') or {}
                image = _extract_image(message)
                if not image:
                    raise RuntimeError(f'no image in response: {str(message.get("content"))[:200]}')
                if image.startswith('http'):
                    img = await client.get(image, timeout=60)
                    img.raise_for_status()
                    mime = img.headers.get('content-type', 'image/png').split(';')[0]
                    image = f'data:{mime};base64,{base64.b64encode(img.content).decode()}'
                return image
            except Exception as e:  # one retry: image models fail transiently
                last_error = e
                logger.warning('generation attempt %d failed: %s', attempt + 1, e)
        raise last_error or RuntimeError('generation failed')
