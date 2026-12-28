import asyncio
import hmac
import logging
import math
import os
import time
from contextlib import suppress
from dataclasses import dataclass

import psutil
from aiohttp import web
from playwright.async_api import Error, TimeoutError as BrowserTimeout, async_playwright

MAX_IMAGE_BYTES = 10 * 1024**2
KEEPALIVE_HTML = '<p style="font-family:sans-serif">keepalive 你好</p>'
logger = logging.getLogger(__name__)


class Failure(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


@dataclass
class Job:
    html: str
    width: int = 800
    device_scale_factor: float = 2
    format: str = 'png'
    quality: int = 85
    timeout_ms: int = 15000

    def validate(self):
        if not isinstance(self.html, str) or not self.html or self.format not in ('png', 'jpeg'):
            raise ValueError
        if len(self.html.encode()) > 2 * 1024**2:
            raise Failure(413, 'too_large', 'HTML exceeds 2 MiB')
        for value, limit in ((self.width, 2000), (self.timeout_ms, 30000), (self.quality, 100)):
            if type(value) is not int or not 1 <= value <= limit:
                raise ValueError
        if type(self.device_scale_factor) not in (int, float) or not 0 < self.device_scale_factor <= 3:
            raise ValueError


async def route_resource(route):
    url = route.request.url
    if url == 'about:blank' or url.startswith(('data:', 'blob:')):
        await route.continue_()
    else:
        await route.abort()


def close_timeout():
    return max(0.05, int(os.getenv('RENDERER_CLOSE_TIMEOUT_MS', '2000')) / 1000)


async def close_resource(resource, drain):
    # A slow close only means the host is stalled; restarting Chromium then costs a cold launch,
    # so the deadline is generous and only a page that will not close at all forces a restart.
    try:
        async with asyncio.timeout(close_timeout()):
            await resource.close()
    except (TimeoutError, Error) as exc:
        drain(f'cleanup {type(exc).__name__}')


async def screenshot(browser, job, max_pixels, drain):
    context = await browser.new_context(
        viewport={'width': job.width, 'height': 1},
        device_scale_factor=job.device_scale_factor,
        java_script_enabled=False,
        accept_downloads=False,
        service_workers='block',
        offline=True,
    )
    try:
        await context.route('**/*', route_resource)
        page = await context.new_page()
        try:
            page.on('popup', lambda popup: popup.close())
            await page.set_content(job.html)
            await page.evaluate('document.fonts.ready')
            height = await page.evaluate(
                'Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 1)'
            )
            pixels = max(1, math.floor(height * job.device_scale_factor + 0.5))
            if pixels > 16000 or height > 16000:
                raise Failure(413, 'too_large', 'Image height exceeds 16000')
            width_px = max(1, math.floor(job.width * job.device_scale_factor + 0.5))
            if width_px * pixels > max_pixels:
                raise Failure(413, 'too_large', 'Image exceeds pixel budget')
            image = await page.screenshot(
                type=job.format,
                quality=job.quality if job.format == 'jpeg' else None,
                clip={'x': 0, 'y': 0, 'width': job.width, 'height': height},
                full_page=True,
                animations='disabled',
            )
            if len(image) > MAX_IMAGE_BYTES:
                raise Failure(413, 'too_large', 'Image exceeds 10 MiB')
            return image, pixels
        finally:
            await close_resource(page, drain)
    finally:
        await close_resource(context, drain)


class Pool:
    def __init__(self):
        self.capacity = max(1, int(os.getenv('RENDERER_CONCURRENCY', '3')))
        self.limit = max(1, int(os.getenv('RENDERER_RESTART_EVERY', '200')))
        self.max_rss = int(os.getenv('RENDERER_MAX_RSS_MB', '900')) * 1024**2
        self.max_pixels = int(os.getenv('RENDERER_MAX_PIXELS', '8000000'))
        # Idle renders keep Chromium's pages resident; under host memory pressure the first
        # request after a quiet period otherwise re-reads the browser from disk and times out.
        self.keepalive = max(0, int(os.getenv('RENDERER_KEEPALIVE_SECONDS', '30')))
        self.keepalive_ms = None
        self.last_used = time.monotonic()
        self.slots = asyncio.Semaphore(self.capacity)
        self.ready = asyncio.Event()
        self.changed = asyncio.Event()
        self.browser = self.process = None
        self.jobs = self.restarts = self.inflight = self.queued = 0
        self.totals = {'ok': 0, 'failed': 0}

    def rss(self):
        if not self.process:
            return 0
        total = 0
        with suppress(psutil.NoSuchProcess):
            for proc in [self.process, *self.process.children(recursive=True)]:
                with suppress(psutil.NoSuchProcess):
                    total += proc.memory_info().rss
        return total

    def drain(self, reason='disconnected'):
        if self.ready.is_set():
            logger.info('Scheduling browser restart: %s', reason)
        self.ready.clear()
        self.changed.set()

    async def supervise(self, chromium):
        while True:
            if not self.ready.is_set() and not self.inflight:
                try:
                    if self.browser:
                        await self.browser.close()
                        self.browser = self.process = None
                        self.restarts += 1
                    self.browser = await chromium.launch(
                        args=[
                            '--disable-dev-shm-usage',
                            '--disable-gpu',
                            '--no-zygote',
                            '--dns-prefetch-disable',
                            '--host-resolver-rules=MAP * ~NOTFOUND',
                            '--js-flags=--max-old-space-size=256',
                        ]
                    )
                    session = await self.browser.new_browser_cdp_session()
                    info = await session.send('SystemInfo.getProcessInfo')
                    self.process = psutil.Process(
                        next(row['id'] for row in info['processInfo'] if row['type'] == 'browser')
                    )
                    await session.detach()
                    self.jobs = 0
                    self.browser.on('disconnected', lambda: self.drain('disconnected'))
                    self.ready.set()
                    logger.info('Browser ready: pid=%d restarts=%d', self.process.pid, self.restarts)
                except Exception as exc:
                    logger.warning('Browser restart failed: %s; retrying', type(exc).__name__)
                    await asyncio.sleep(1)
                    continue
            self.changed.clear()
            await self.changed.wait()

    async def run(self, job):
        if self.queued + self.inflight >= 2 * self.capacity:
            raise Failure(503, 'busy', 'Render queue is full')
        self.queued += 1
        try:
            async with self.slots:
                while not self.ready.is_set():
                    await self.ready.wait()
                self.queued -= 1
                self.inflight += 1
                self.last_used = time.monotonic()
                self.jobs += 1
                if self.jobs >= self.limit:
                    self.drain('job limit')
                try:
                    return await screenshot(self.browser, job, self.max_pixels, self.drain)
                except asyncio.CancelledError:
                    self.drain('job cancelled')
                    raise
                finally:
                    self.inflight -= 1
                    self.queued += 1
                    if self.rss() >= self.max_rss:
                        self.drain('RSS limit')
                    self.changed.set()
        finally:
            self.queued -= 1

    async def warm(self):
        """Render a tiny page while idle so the browser stays hot; restart it if that fails."""
        while True:
            await asyncio.sleep(self.keepalive)
            if (
                not self.ready.is_set()
                or self.inflight
                or self.queued
                or time.monotonic() - self.last_used < self.keepalive
            ):
                continue
            async with self.slots:
                if not self.ready.is_set() or self.inflight:
                    continue
                self.inflight += 1
                start = time.monotonic()
                try:
                    async with asyncio.timeout(15):
                        await screenshot(
                            self.browser,
                            Job(html=KEEPALIVE_HTML, width=320, device_scale_factor=1),
                            self.max_pixels,
                            self.drain,
                        )
                    self.keepalive_ms = round((time.monotonic() - start) * 1000)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.keepalive_ms = None
                    self.drain(f'keepalive {type(exc).__name__}')
                finally:
                    self.inflight -= 1
                    self.last_used = time.monotonic()
                    if self.rss() >= self.max_rss:
                        self.drain('RSS limit')
                    self.changed.set()

    async def health(self, request):
        return web.json_response(
            {
                'status': 'ok' if self.ready.is_set() else 'degraded',
                'version': os.getenv('RENDERER_VERSION', 'dev'),
                'inflight': self.inflight,
                'queued': self.queued,
                'browser': {
                    'pid': self.process.pid if self.process else None,
                    'rss_bytes': self.rss(),
                    'jobs_since_restart': self.jobs,
                    'restarts': self.restarts,
                    'keepalive_ms': self.keepalive_ms,
                },
                'totals': self.totals,
            }
        )

    async def render(self, request):
        start = time.monotonic()
        try:
            token = os.getenv('RENDERER_TOKEN')
            if token and not hmac.compare_digest(
                request.headers.get('Authorization', '').encode(), f'Bearer {token}'.encode()
            ):
                raise Failure(401, 'unauthorized', 'Bearer token required')
            try:
                job = Job(**await request.json())
                job.validate()
            except web.HTTPRequestEntityTooLarge:
                raise Failure(413, 'too_large', 'Request body is too large')
            except (ValueError, TypeError, RecursionError):
                raise Failure(400, 'invalid_input', 'Invalid render parameters')
            try:
                async with asyncio.timeout(job.timeout_ms / 1000):
                    image, height = await self.run(job)
            except (TimeoutError, BrowserTimeout):
                raise Failure(504, 'timeout', 'Render deadline exceeded')
            except Error:
                raise Failure(500, 'render_failed', 'Browser could not render the page')
        except Failure as err:
            self.totals['failed'] += 1
            return web.json_response({'error': {'code': err.code, 'message': err.message}}, status=err.status)
        self.totals['ok'] += 1
        return web.Response(
            body=image,
            content_type=f'image/{job.format}',
            headers={
                'X-Render-Width': str(max(1, math.floor(job.width * job.device_scale_factor + 0.5))),
                'X-Render-Height': str(height),
                'X-Render-Ms': str(round((time.monotonic() - start) * 1000)),
            },
        )


def application():
    pool = Pool()
    app = web.Application(client_max_size=13 * 1024**2)

    async def lifecycle(app):
        async with async_playwright() as driver:
            tasks = [asyncio.create_task(pool.supervise(driver.chromium))]
            if pool.keepalive:
                tasks.append(asyncio.create_task(pool.warm()))
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with suppress(asyncio.CancelledError):
                        await task
                if pool.browser:
                    await pool.browser.close()

    app.cleanup_ctx.append(lifecycle)
    app.add_routes([web.get('/healthz', pool.health), web.post('/v1/render', pool.render)])
    return app


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    web.run_app(application(), port=8080, access_log=None)
