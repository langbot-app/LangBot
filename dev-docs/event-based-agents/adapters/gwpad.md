# GWPad adapter acceptance record

The adapter in `src/langbot/pkg/platform/adapters/gwpad/` registers as `gwpad`. Its Local and Cloud modes share the GWPad v2 message format. The existing `wechatpad` registration is unchanged.

## Configuration

| Key | Local | Cloud |
| --- | --- | --- |
| `mode` | `local` (default) | `cloud` |
| `access_token` | Account credential sent as `X-Access-Token` | Account credential sent as `X-Cloud-Access-Token` |
| `api_url` | Required, HTTP(S) origin with optional `/api` | Defaults to `https://api.gwpad.com/v1` |
| `websocket_url` | Required, WS(S) origin with optional `/ws/sync` | Defaults to WSS at the API authority with `/ws/sync` |
| `ignore_notices` | Defaults to true | Same as Local |

GWPad owns login. The client checks `GET /Login/GetLoginStatus?autoLogin=false`, exchanges the token at `POST /Runtime/WebSocketTicket` and opens `/ws/sync` with a fresh ticket. The reader and chat consumer share a bounded queue. The adapter checks the signed-in account every 30 seconds while the socket is open. Account logout closes the socket and enters the existing sign-in wait. An identity mismatch stops the adapter. Channels videos have a dedicated bounded worker and can arrive after later text. During a burst that fills the video queue, an extra card delivers its summary immediately. In-memory deduplication covers the last 1,024 successfully dispatched chat/message pairs per bot and resets on shutdown. There is no durable replay guarantee.

## Coverage on 2026-12-13

Evidence is **unit** on macOS with Python 3.12 and the in-tree SDK 0.7.35. The test server in `tests/unit_tests/platform/test_gwpad_eba_adapter.py` binds to loopback on an ephemeral port. Local uses HTTP and WS. Cloud uses HTTPS and WSS with an ephemeral certificate trusted only by the test client. Both simulate status, ticket exchange, reconnect, duplicate delivery, direct and group messages, text replies and shutdown. Other gateway operations use fixtures.

| Event or API | Evidence | Behavior |
| --- | --- | --- |
| `message.received` | unit | Incoming v2 chats, exact listener before generic listeners, legacy conversion, self and recipient filters |
| `send_message` | unit | Private and group targeting, ordered requests and string receipt IDs |
| `reply_message` | unit | Original conversation, optional text or media quote, context and sender checks |
| `message.deleted` | unit | A structured recall must identify an original message in the same conversation. Repeated recalls are deduplicated |
| `get_group_list`, `get_group_info` | unit | Group IDs, details and ownership when supplied |
| `get_group_member_info`, `get_group_member_list`, `get_user_info` | unit | Per-room membership and exact contact matching |
| `call_platform_api` | unit | Only `send_video` and `send_location`. Unknown fields and unsupported actions are rejected before sending |

| Component | Receive | Send |
| --- | --- | --- |
| Source | unit, string ID and timestamp | Metadata only |
| Plain | unit, whitespace preserved | unit, contiguous text batched and split at paragraph or sentence boundaries when possible |
| At, AtAll | unit, structured mention IDs plus original text | unit, group text mentions |
| Image | unit, CDN or offset-based chunks | unit, Base64 |
| File | unit, binary endpoint | unit, name and Base64 |
| Voice | unit, completed transcript or binary endpoint and duration | unit, native SILK or FFmpeg and pilk conversion in 58-second parts |
| WeChatEmoji | unit, MD5 and size | unit, MD5 and size |
| WeChatLink | unit, link card | unit, structured app message |
| Quote | unit, app reference | unit, `quote_origin=True` on the first payload. Group text with both policies uses one native mention in place of the quote. Standalone outbound Quote is unsupported |
| Mixed chain | unit, mentions and text | unit, text, image, file, voice, emoji and link |
| WeChatMiniPrograms | unit, summary if incomplete | unit, structured card without quote |
| Video | unit, types 43 and 62 delivered as File after chunk validation | unit, `send_video` with automatic or manual cover and duration in seconds |
| Location | unit, readable text | unit, `send_location` with latitude, longitude and label |
| Face, Forward, Unknown | Partial, unavailable media use Unknown. Generic app messages use their public text when available | Unsupported components raise NotSupportedError before transmission |

## Group mentions on 2026-12-13

The loopback Local and Cloud tests deliver a structured group mention through WebSocket, handle a reconnect and verify a single `/Msg/SendTxt` request with the original sender ID in `At`. A policy test exercises both a notice and a regular reply with `at-sender` and `quote-origin` enabled. The client caches group names per account and room and falls back to the target ID on lookup failure. The adapter never retries an uncertain send as a quote. This is **unit** evidence only. Native notification delivery on the receiving device remains unverified.

## Comparison with the AstrBot WPP adapter

- The corresponding WPP send and receive paths cover native mentions, ordered replies, quotes, long text, media and cards. Here the standard LangBot components remain the primary interface. See the [plugin examples](../../../docs/zh/usage/platforms/wechat/gwpad.mdx) for video and location. An outgoing File still sends a document. FFmpeg supplies missing video metadata and decodes non-SILK audio. Install the media requirements alongside the adapter.
- Text uses a 500-character quoted head and up to 6,000 characters per regular part. This is a local splitting policy. Each native mention belongs to its own part. Text and location share the gateway's second-based message ID path, so successive sends in the same conversation are spaced apart. A failed part stops the rest of the chain.
- Group member data is cached for 15 minutes per account and group, with 30 seconds of negative caching. Group lookups enrich later sender display names. Contact cards, notes, chat history previews and Channels cards can be read as text. An enabled Channels download attaches a verified local file when available.
- Service accounts, File Transfer and structured payment notifications are skipped by default. Group admission precedes agent rules. Only specified private sender IDs may use the reserved /gwpad commands. Localized system notifications trigger a roster refresh. Only validated roster differences produce events.
- Test evidence includes malformed and incomplete downloads, HD image fallback, unfinished transcripts, conversation mismatches, location escaping, native video payloads and same-chat send ordering. The 10 MiB remote-read limit applies to ordinary video, while Channels streams separately. Synthetic fixtures only establish the gateway request shape.

## Group and media extensions on 2026-12-13

| Path | Evidence | Behavior |
| --- | --- | --- |
| `group.member_joined`, `group.member_left` | unit | Explicitly listed groups. Baseline reset on reconnect. System notice hints and five-minute polling. Missing transitions between snapshots cannot be recovered. |
| Welcome and idle topics | unit | Disabled by default. Grouped native mentions on join. Idle text is opt-in, fixed and one-shot per new activity. |
| Commands and allowlist | unit | Exact private sender IDs, recipient check, two-minute freshness and message deduplication. Changes last until restart. Empty initial list allows all, removing the last entry denies all. |
| Voice and video | local codec | FFmpeg 9.0, imageio-ffmpeg 0.8.2 and pilk 0.2.4. A generated 59-second WAV produced 58-second and 1-second Tencent SILK segments. A 1.4-second MP4 produced a JPEG cover and a two-second integer duration. |
| Channels media | loopback | Simulated detail and partial HTTP responses. Exact object, byte counts, ranges and MP4 box boundaries checked. The test rejects foreign URLs and malformed or incomplete responses. A separate local transfer of a padded synthetic MP4 (255,433,114 bytes) used 25 ranges, matched SHA-256 and decoded with FFmpeg. |

The direct card path depends on GWPad returning object details and a verified download URL. No real CDN source was used for the large-file test. Cache storage is local to the LangBot process. A remote plugin runtime needs shared storage to open the path. See the [configuration guide](../../../docs/zh/usage/platforms/wechat/gwpad.mdx) for switches and commands.

GWPad send receipts validate nested return codes and routing fields when present. A locally accepted prefix of a multipart message is preserved in the partial-send error, including exact 64-bit image IDs. Later parts are skipped and the response never implies that the receiver rendered the message.

## Remaining acceptance

Run `uv run pytest tests/unit_tests/platform/test_gwpad_eba_adapter.py -q` from the repository root. The opt-in direct probe accepts `GWPAD_ACCESS_TOKEN`, `GWPAD_TEST_CHAT`, `GWPAD_API_URL` and `GWPAD_WEBSOCKET_URL` from the environment. Run `uv run python tests/e2e/live_gwpad_eba_probe.py --mode local` or use `--mode cloud`. Send one message from the designated test chat. The probe observes by default. Only supply `--reply` to test a single quoted text reply in that chat. Its summary goes to `data/temp/gwpad_eba_probe.jsonl` without account IDs or message content.

Live and standalone plugin acceptance remain **blocked** pending signed-in test accounts, a receiving client and the Linux acceptance environment. No live calls, destructive actions, standalone plugin or evidence JSONL were produced. Follow [the acceptance checklist](./acceptance-checklist.md) with `uv run lbp rt`, `uv run main.py --standalone-runtime` and an EBA listener plugin. Verify message rendering, attachment contents and clickable media quotes on the receiving device for each account mode. An accepted gateway receipt alone cannot confirm delivery.


## Local integration build

The workspace resource manager can start a saved GWPad bot's QR flow from the wizard or bot detail. The backend scopes temporary handles by workspace, account, bot, mode and credential. The default local gateway and official Cloud endpoint use separate credentials. The optional administrator credential is used only to create a token on the matching fixed endpoint. An online account is required before attaching the event stream. The local integration tests in `tests/unit_tests/platform/test_gwpad_login.py` use synthetic responses. Real device approval and Cloud account checks are separate acceptance steps.
