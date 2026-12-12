# GWPad adapter acceptance record

The adapter in `src/langbot/pkg/platform/adapters/gwpad/` registers as `gwpad`. Its Local and Cloud modes share the GWPad v2 message format. The existing `wechatpad` registration is unchanged.

## Configuration

| Key | Local | Cloud |
| --- | --- | --- |
| `mode` | `local` (default) | `cloud` |
| `access_token` | Account credential sent as `X-Access-Token` | Account credential sent as `X-Cloud-Access-Token` |
| `api_url` | Required, HTTP(S) origin with optional `/api` | Defaults to `https://api.gwpad.com/v1` |
| `websocket_url` | Required, WS(S) origin with optional `/ws/sync` | Defaults to WSS at the API authority with `/ws/sync` |

GWPad owns login. The client checks `GET /Login/GetLoginStatus?autoLogin=false`, exchanges the token at `POST /Runtime/WebSocketTicket` and opens `/ws/sync` with a fresh ticket. The reader and one ordered consumer share a bounded queue. In-memory deduplication covers the last 1,024 successfully dispatched chat/message pairs per bot and resets on shutdown. There is no durable replay guarantee.

## Coverage on 2026-12-12

Evidence is **unit** on macOS with Python 3.12 and the in-tree SDK 0.7.35. The test server in `tests/unit_tests/platform/test_gwpad_eba_adapter.py` binds to loopback on an ephemeral port. Local uses HTTP and WS. Cloud uses HTTPS and WSS with an ephemeral certificate trusted only by the test client. Both simulate status, ticket exchange, reconnect, duplicate delivery, direct and group messages, text replies and shutdown. Other gateway operations use fixtures.

| Event or API | Evidence | Behavior |
| --- | --- | --- |
| `message.received` | unit | Incoming v2 chats, exact listener before generic listeners, legacy conversion, self and recipient filters |
| `send_message` | unit | Private and group targeting, ordered requests and string receipt IDs |
| `reply_message` | unit | Original conversation, optional text or media quote, context and sender checks |
| Platform-specific actions | None declared | No unrestricted request passthrough |

| Component | Receive | Send |
| --- | --- | --- |
| Source | unit, string ID and timestamp | Metadata only |
| Plain | unit, whitespace preserved | unit, contiguous text batched |
| At, AtAll | unit, structured mention IDs plus original text | unit, group text mentions |
| Image | unit, CDN or offset-based chunks | unit, Base64 |
| File | unit, binary endpoint | unit, name and Base64 |
| Voice | unit, binary endpoint and duration | unit, SILK and seconds converted to milliseconds |
| WeChatEmoji | unit, MD5 and size | unit, MD5 and size |
| WeChatLink | unit, link card | unit, structured app message |
| Quote | unit, app reference | unit, `quote_origin=True` on the first payload. No standalone outbound Quote or simultaneous text mention |
| Mixed chain | unit, mentions and text | unit, text, image, file, voice, emoji and link |
| Face, Forward, video, Unknown | Partial, unavailable media and video use Unknown. Generic app messages use their public text when available | Unsupported components raise NotSupportedError before transmission |

## Remaining acceptance

Run `uv run pytest tests/unit_tests/platform/test_gwpad_eba_adapter.py -q` from the repository root. The opt-in direct probe accepts `GWPAD_ACCESS_TOKEN`, `GWPAD_TEST_CHAT`, `GWPAD_API_URL` and `GWPAD_WEBSOCKET_URL` from the environment. Run `uv run python tests/e2e/live_gwpad_eba_probe.py --mode local` or use `--mode cloud`. Send one message from the designated test chat. The probe observes by default. Only supply `--reply` to test a single quoted text reply in that chat. Its summary goes to `data/temp/gwpad_eba_probe.jsonl` without account IDs or message content.

Live and standalone plugin acceptance remain **blocked** pending signed-in test accounts, a receiving client and the Linux acceptance environment. No live calls, destructive actions, standalone plugin or evidence JSONL were produced. Follow [the acceptance checklist](./acceptance-checklist.md) with `uv run lbp rt`, `uv run main.py --standalone-runtime` and an EBA listener plugin. Verify message rendering, attachment contents and clickable media quotes on the receiving device for each account mode. An accepted gateway receipt alone cannot confirm delivery.
