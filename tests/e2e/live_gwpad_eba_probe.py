"""Opt-in GWPad adapter smoke test. Receive one event from a designated test chat."""

import argparse
import asyncio
import json
import os
from pathlib import Path

from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events, message

from langbot.pkg.platform.adapters.gwpad import GWPadAdapter
from langbot.pkg.utils import httpclient


class ProbeLogger(AbstractEventLogger):
    async def info(self, text, **kwargs):
        print(text)

    warning = error = debug = info


async def probe(args):
    config = {
        'mode': args.mode,
        'access_token': os.environ['GWPAD_ACCESS_TOKEN'],
        'api_url': os.getenv('GWPAD_API_URL', ''),
        'websocket_url': os.getenv('GWPAD_WEBSOCKET_URL', ''),
    }
    target = os.environ['GWPAD_TEST_CHAT'].strip()
    if not target:
        raise ValueError('Set GWPAD_TEST_CHAT to the designated chat ID')
    bot = GWPadAdapter(config, ProbeLogger())
    done = asyncio.Event()
    evidence = Path('data/temp/gwpad_eba_probe.jsonl')
    evidence.parent.mkdir(parents=True, exist_ok=True)
    report = {'mode': args.mode, 'status': 'timeout', 'reply': 'skipped'}

    async def observe(event, adapter):
        if event.chat_id != target or done.is_set():
            return
        report.update(
            status='received',
            event=event.type,
            adapter=event.adapter_name,
            chat_type=event.chat_type.value,
            components=[part.type for part in event.message_chain.root],
        )
        if args.reply:
            try:
                await adapter.reply_message(
                    event, message.MessageChain([message.Plain(text='GWPad probe OK')]), quote_origin=True
                )
                report['reply'] = 'acknowledged'
            except Exception as exc:
                report.update(status='failed', reply=type(exc).__name__)
        done.set()

    bot.register_listener(events.MessageReceivedEvent, observe)
    task = asyncio.create_task(bot.run_async())
    try:
        await asyncio.wait_for(done.wait(), args.timeout)
    except TimeoutError:
        pass
    finally:
        await bot.kill()
        await httpclient.close_all()
        with evidence.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(report) + '\n')
        print(json.dumps(report))
    if task.done() and not task.cancelled():
        task.result()
    return 0 if report['status'] == 'received' else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=['local', 'cloud'], required=True)
    parser.add_argument('--timeout', type=int, default=90)
    parser.add_argument('--reply', action='store_true', help='Send one quoted text reply in GWPAD_TEST_CHAT')
    raise SystemExit(asyncio.run(probe(parser.parse_args())))
