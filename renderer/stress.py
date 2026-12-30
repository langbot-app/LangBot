import argparse
import asyncio
import json
import time

from aiohttp import ClientSession


async def exercise(url, count, concurrency, boundary=False):
    async with ClientSession(base_url=url) as client:

        async def idle():
            async with asyncio.timeout(30):
                while True:
                    async with client.get('/healthz') as response:
                        state = await response.json()
                    if state['status'] == 'ok' and not state['inflight'] and not state['queued']:
                        return state
                    await asyncio.sleep(0.1)

        before = await idle()
        remaining = iter(range(count))

        async def worker():
            for index in remaining:
                payload = {'html': f'<h1>LangBot #{index}</h1><p>你好 🌈</p>'}
                if boundary:
                    payload.update(width=1000, device_scale_factor=2)
                    payload['html'] = (
                        '<style>body{margin:0;height:2000px;background:linear-gradient(teal,navy)}</style>'
                        + payload['html'].replace('<h1>', '<h1 style="margin:0">')
                    )
                async with client.post('/v1/render', json=payload) as response:
                    response.raise_for_status()
                    if boundary:
                        assert (response.headers['X-Render-Width'], response.headers['X-Render-Height']) == (
                            '2000',
                            '4000',
                        )
                    if not (await response.read()).startswith(b'\x89PNG'):
                        raise ValueError('Expected PNG')

        start = time.monotonic()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        print(
            json.dumps(
                {
                    'count': count,
                    'concurrency': concurrency,
                    'seconds': round(time.monotonic() - start, 2),
                    'before': before,
                    'after': await idle(),
                }
            )
        )


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('url')
    parser.add_argument('--count', type=int, default=1000)
    parser.add_argument('--concurrency', type=int, default=3)
    parser.add_argument('--boundary', action='store_true', help='Request three 8 MP images concurrently')
    args = parser.parse_args()
    asyncio.run(
        exercise(args.url, 3 if args.boundary else args.count, 3 if args.boundary else args.concurrency, args.boundary)
    )
