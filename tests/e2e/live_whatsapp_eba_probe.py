"""Live probe for the WhatsApp Omni adapter.

This is an auxiliary diagnostic, not EBA acceptance evidence. It serves the
adapter's unified webhook on a local port, waits for a real inbound WhatsApp
message (point a public HTTPS tunnel at it and send one from your phone), then
exercises the outbound APIs and writes JSONL evidence.

    export WHATSAPP_ACCESS_TOKEN=... WHATSAPP_PHONE_NUMBER_ID=... \
           WHATSAPP_WABA_ID=... WHATSAPP_VERIFY_TOKEN=... WHATSAPP_APP_SECRET=...
    uv run python tests/e2e/live_whatsapp_eba_probe.py --verify-only
    uv run python tests/e2e/live_whatsapp_eba_probe.py --component-sweep --platform-api
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
from typing import Any

from quart import Quart, request

from langbot.pkg.platform.adapters.whatsapp.adapter import WhatsAppAdapter
from langbot.pkg.utils import httpclient
from langbot_plugin.api.definition.abstract.platform.event_logger import AbstractEventLogger
from langbot_plugin.api.entities.builtin.platform import events as platform_events
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.runner.interaction import InteractionAction, InteractionRequest

SECRET_KEYS = {'access_token', 'app_secret', 'verify_token', 'authorization', 'token', 'secret'}


class ProbeLogger(AbstractEventLogger):
    async def info(self, text, images=None, message_session_id=None, no_throw=True):
        print(f'[info] {text}')

    async def debug(self, text, images=None, message_session_id=None, no_throw=True):
        print(f'[debug] {text}')

    async def warning(self, text, images=None, message_session_id=None, no_throw=True):
        print(f'[warning] {text}')

    async def error(self, text, images=None, message_session_id=None, no_throw=True):
        print(f'[error] {text}')


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: '<redacted>' if key.lower() in SECRET_KEYS else redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def summarize_event(event: platform_events.EBAEvent) -> dict:
    data: dict[str, Any] = {
        'type': event.type,
        'adapter_name': event.adapter_name,
        'timestamp': event.timestamp,
    }
    for field in ('message_id', 'chat_id', 'chat_type', 'action', 'data', 'callback_token'):
        if hasattr(event, field):
            value = getattr(event, field)
            if hasattr(value, 'value'):
                value = value.value
            data[field] = redact(value)
    if getattr(event, 'sender', None) is not None:
        data['sender'] = event.sender.model_dump()
    if getattr(event, 'group', None) is not None:
        data['group'] = event.group.model_dump()
    if getattr(event, 'message_chain', None) is not None:
        data['message_chain'] = event.message_chain.model_dump()
    return data


def record_api(results: list[dict[str, Any]], name: str, ok: bool, result: Any = None, error: Exception | None = None):
    entry: dict[str, Any] = {'name': name, 'ok': ok}
    if result is not None:
        entry['result'] = redact(result)
    if error is not None:
        entry['error'] = repr(error)
    results.append(entry)
    print('WHATSAPP_EBA_API', json.dumps(entry, ensure_ascii=False, default=str))


async def run_api(results: list[dict[str, Any]], name: str, func):
    try:
        result = await func()
        record_api(results, name, True, result)
        return result
    except Exception as exc:
        record_api(results, name, False, error=exc)
        return None


def record_skipped(results: list[dict[str, Any]], name: str, reason: str):
    entry = {'name': name, 'ok': None, 'skipped': reason}
    results.append(entry)
    print('WHATSAPP_EBA_API', json.dumps(entry, ensure_ascii=False, default=str))


def config_from_env() -> dict:
    config = {
        'access_token': os.getenv('WHATSAPP_ACCESS_TOKEN', ''),
        'phone_number_id': os.getenv('WHATSAPP_PHONE_NUMBER_ID', ''),
        'waba_id': os.getenv('WHATSAPP_WABA_ID', ''),
        'verify_token': os.getenv('WHATSAPP_VERIFY_TOKEN', ''),
        'app_secret': os.getenv('WHATSAPP_APP_SECRET', ''),
        'graph_api_version': os.getenv('WHATSAPP_GRAPH_API_VERSION', ''),
        'fallback_template_name': os.getenv('WHATSAPP_FALLBACK_TEMPLATE_NAME', ''),
        'fallback_template_language': os.getenv('WHATSAPP_FALLBACK_TEMPLATE_LANGUAGE', ''),
    }
    missing = [
        key
        for key in ('access_token', 'phone_number_id', 'waba_id', 'verify_token', 'app_secret')
        if not config.get(key)
    ]
    if missing:
        raise RuntimeError(f'Missing required WhatsApp env vars for fields: {missing}')
    return config


def media_component(path: str | None, kind: str):
    """Build one outbound media component from a local file, or None when absent."""
    if not path:
        return None
    data = Path(path).read_bytes()
    encoded = base64.b64encode(data).decode('ascii')
    if kind == 'image':
        return platform_message.Image(base64=f'data:image/png;base64,{encoded}')
    if kind == 'audio':
        return platform_message.Voice(base64=encoded)
    return platform_message.File(name=Path(path).name, base64=encoded)


async def verify_handshake(args: argparse.Namespace, adapter: WhatsAppAdapter) -> bool:
    """Run Meta's GET verification handshake against the local server."""
    url = f'http://{args.host}:{args.port}/callback'
    params = {
        'hub.mode': 'subscribe',
        'hub.verify_token': adapter.config['verify_token'],
        'hub.challenge': '1158201444',
    }
    async with httpclient.get_session(trust_env=True).get(url, params=params) as response:
        body = await response.text()
    ok = response.status == 200 and body == '1158201444'
    print('WHATSAPP_EBA_HANDSHAKE', json.dumps({'status': response.status, 'body': body, 'ok': ok}))
    return ok


async def run_probe(args: argparse.Namespace):
    adapter = WhatsAppAdapter(config_from_env(), ProbeLogger())
    events: list[platform_events.EBAEvent] = []
    api_results: list[dict[str, Any]] = []
    first_message = asyncio.Event()
    log_path = Path(args.log)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    async def listener(event, _adapter):
        events.append(event)
        summary = summarize_event(event)
        with log_path.open('a', encoding='utf-8') as fp:
            fp.write(json.dumps(summary, ensure_ascii=False, default=str) + '\n')
        print('WHATSAPP_EBA_EVENT', json.dumps(summary, ensure_ascii=False, default=str))
        if isinstance(event, platform_events.MessageReceivedEvent):
            first_message.set()

    adapter.register_listener(platform_events.EBAEvent, listener)

    app = Quart(__name__)

    @app.route('/callback', methods=['GET', 'POST'])
    async def callback():
        return await adapter.handle_unified_webhook('probe', '', request)

    server_task = asyncio.create_task(app.run_task(host=args.host, port=args.port))
    try:
        await asyncio.sleep(1)
        handshake_ok = await verify_handshake(args, adapter)
        if args.verify_only:
            print('WHATSAPP_EBA_SUMMARY', json.dumps({'handshake_ok': handshake_ok}, ensure_ascii=False))
            return

        await asyncio.wait_for(first_message.wait(), timeout=args.timeout)
        first = next(event for event in events if isinstance(event, platform_events.MessageReceivedEvent))
        chat_id = str(first.chat_id)
        target_type = 'group' if first.group is not None else 'person'

        await run_api(
            api_results,
            'reply_message',
            lambda: adapter.reply_message(
                first, platform_message.MessageChain([platform_message.Plain(text=args.reply_text)])
            ),
        )
        await run_api(
            api_results,
            'reply_message_quote_origin',
            lambda: adapter.reply_message(
                first,
                platform_message.MessageChain([platform_message.Plain(text=f'{args.reply_text} (quoted)')]),
                True,
            ),
        )
        await run_api(
            api_results,
            'send_message',
            lambda: adapter.send_message(
                target_type, chat_id, platform_message.MessageChain([platform_message.Plain(text=args.reply_text)])
            ),
        )
        await run_api(
            api_results,
            'send_interaction',
            lambda: adapter.send_interaction(
                target_type,
                chat_id,
                InteractionRequest(
                    kind='confirmation',
                    title='WhatsApp EBA probe',
                    description='Did this interactive message arrive?',
                    actions=[InteractionAction(id='yes', label='Yes'), InteractionAction(id='no', label='No')],
                ),
                'probe-token',
            ),
        )

        if args.component_sweep:
            for kind, path in (('image', args.image_path), ('audio', args.audio_path), ('file', args.file_path)):
                component = media_component(path, kind)
                if component is None:
                    record_skipped(api_results, f'send_message.{kind}', f'no --{kind}-path provided')
                    continue
                await run_api(
                    api_results,
                    f'send_message.{kind}',
                    lambda component=component: adapter.send_message(
                        target_type, chat_id, platform_message.MessageChain([component])
                    ),
                )
            await run_api(
                api_results,
                'send_message.mixed',
                lambda: adapter.send_message(
                    target_type,
                    chat_id,
                    platform_message.MessageChain(
                        [
                            platform_message.Plain(text='mixed chain'),
                            platform_message.At(target=chat_id, display='you'),
                        ]
                    ),
                ),
            )

        if args.platform_api:
            await run_api(
                api_results,
                'call_platform_api.get_phone_number_info',
                lambda: adapter.call_platform_api('get_phone_number_info', {}),
            )
            await run_api(
                api_results,
                'call_platform_api.get_business_profile',
                lambda: adapter.call_platform_api('get_business_profile', {}),
            )
            await run_api(
                api_results,
                'call_platform_api.list_templates',
                lambda: adapter.call_platform_api('list_templates', {'limit': 25}),
            )
            await run_api(
                api_results,
                'call_platform_api.send_interactive_list',
                lambda: adapter.call_platform_api(
                    'send_interactive_list',
                    {
                        'to': chat_id,
                        'body': 'Pick one',
                        'sections': [{'title': 'Options', 'rows': [{'id': 'a', 'title': 'First'}]}],
                    },
                ),
            )
            await run_api(api_results, 'upload_file', lambda: adapter.upload_file(b'probe', 'probe.txt'))
            await run_api(api_results, 'get_file_url', lambda: adapter.get_file_url('media-id'))

        if args.mark_read:
            await run_api(
                api_results,
                'call_platform_api.mark_as_read',
                lambda: adapter.call_platform_api('mark_as_read', {'message_id': str(first.message_id)}),
            )
    finally:
        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass
        await adapter.kill()

    summary = {
        'events': [event.type for event in events],
        'api_results': api_results,
        'log': str(log_path),
    }
    print('WHATSAPP_EBA_SUMMARY', json.dumps(summary, ensure_ascii=False, default=str))


def main():
    parser = argparse.ArgumentParser(description='Live WhatsApp EBA adapter probe')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=5314)
    parser.add_argument('--timeout', type=float, default=300)
    parser.add_argument('--log', default='data/temp/whatsapp_eba_probe.jsonl')
    parser.add_argument('--reply-text', default='WhatsApp EBA probe reply')
    parser.add_argument('--verify-only', action='store_true', help='Only run the GET verification handshake')
    parser.add_argument('--component-sweep', action='store_true', help='Send image, audio and file components')
    parser.add_argument('--platform-api', action='store_true', help='Call the platform-specific actions')
    parser.add_argument('--mark-read', action='store_true', help='Mark the first inbound message as read')
    parser.add_argument('--image-path', default='')
    parser.add_argument('--audio-path', default='')
    parser.add_argument('--file-path', default='')
    args = parser.parse_args()
    asyncio.run(run_probe(args))


if __name__ == '__main__':
    main()
