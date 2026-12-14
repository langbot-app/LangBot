"""Listen for a real Zalo message. Set ZALO_BOT_TOKEN and opt in with --reply."""

import argparse
import asyncio
import json
import os
from pathlib import Path

from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events, message as msg

from langbot.pkg.platform.adapters.zalo import ZaloAdapter


class ProbeLogger(AbstractEventLogger):
    async def info(self, text, *args, **kwargs):
        print(text)

    debug = warning = error = info


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reply', action='store_true', help='Post a test reply to the first inbound chat')
    parser.add_argument('--timeout', type=int, default=120)
    args = parser.parse_args()
    path = Path('data/temp/zalo_eba_probe.jsonl')
    path.parent.mkdir(parents=True, exist_ok=True)
    bot = ZaloAdapter({'token': os.environ['ZALO_BOT_TOKEN']}, ProbeLogger())
    observed = asyncio.Event()
    record = {'passed': [], 'failed': [], 'skipped': [] if args.reply else ['reply_message'], 'events': []}

    async def received(event, adapter):
        record['events'].append(event.type)
        record['chat_type'] = event.chat_type.value
        record['components'] = [part.type for part in event.message_chain]
        try:
            if args.reply:
                await adapter.reply_message(event, msg.MessageChain([msg.Plain(text='Zalo EBA probe')]))
                record['passed'].append('reply_message')
        except Exception as exc:
            record['failed'].append(type(exc).__name__)
        finally:
            observed.set()

    bot.register_listener(events.MessageReceivedEvent, received)
    try:
        await bot.call_platform_api('get_me')
        record['passed'].append('get_me')
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(bot.run_async())
            await asyncio.wait_for(observed.wait(), args.timeout)
            task.cancel()
    except Exception as exc:
        record['failed'].append(type(exc).__name__)
        raise
    finally:
        await bot.kill()
        with path.open('a', encoding='utf-8') as output:
            print(json.dumps(record), file=output)
        print(record)
    if record['failed']:
        raise SystemExit(1)


if __name__ == '__main__':
    asyncio.run(main())
