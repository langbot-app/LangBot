import argparse
import asyncio
import json
import time

from aiohttp import ClientSession


async def exercise(url, count, concurrency):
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
                async with client.post(
                    '/v1/render', json={'html': f'<h1>LangBot #{index}</h1><p>你好 🌈</p>'}
                ) as response:
                    response.raise_for_status()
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
    args = parser.parse_args()
    asyncio.run(exercise(args.url, args.count, args.concurrency))
