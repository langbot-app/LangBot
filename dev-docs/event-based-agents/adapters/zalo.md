# Zalo Bot adapter

The built-in `zalo-omni` adapter lives in `src/langbot/pkg/platform/adapters/zalo/`. It uses the [Zalo Bot Platform](https://bot.zaloplatforms.com/) JSON API. It is community maintained (`spec.community_maintained: true`). Polling and Webhook delivery share the same event converter, bounded duplicate cache and sequential dispatch. The adapter does not take over a webhook registered to another URL.

## Setup

| Field | Required | Meaning |
| --- | --- | --- |
| `token` | Yes | Zalo Bot token, supplied manually or filled by the QR dialog |
| `one-click-bind` | No | Display-only control for the Zalo private bot QR flow |
| `connection_mode` | No | `auto` (default), `polling` or `webhook` |
| `webhook_url` | No | Display only. The adapter builds the callback from the trusted instance configuration and the bound bot UUID. |

The adapter calls Zalo’s `/agent/request-login` and `/agent/get-login-status` endpoints directly. The WebUI starts, polls and cancels sessions under `/api/v1/platform/adapters/zalo/login`. The matching `platform.setup.zalo.*` operations require `resource.manage`. They have no agent exposure because the status response returns the token once. The UI handles authorization, including when invoked from the Workspace assistant. Existing bot operations accept the adapter ID and config without changes to the SDK, MCP or lbctl.

## Cloud V2

Core uses the normal platform registry and checks the Workspace entitlement before starting or polling a login. A denial for `platform.zalo`, `platform.zalo-omni` or `platform.zalo-eba` applies. Cancellation remains available after a downgrade. Login sessions live on the initiating Core for at most five minutes of usable time, scoped to the instance, Workspace, placement generation and principal. Request a fresh QR after a restart or placement change. Allow outbound HTTPS to `bot.zaloplatforms.com`, `bot-api.zaloplatforms.com` and the image hosts used by Zalo. Space maintains its own plan catalog and serves `/platforms/zalo.svg`.

### Webhook lifecycle

Auto selects Webhook only on Cloud with a configured HTTPS prefix. Core checks `api.webhook_prefix` then `api.extra_webhook_prefix`. The adapter checks `getWebhookInfo` and registers its own URL and a fresh secret with `setWebhook`. Switching to polling only calls `deleteWebhook` for an exact URL match. Shutdown does not unregister because a replacement process may already own the route.

The unified endpoint checks the bot placement and the adapter verifies the `X-Bot-Api-Secret-Token` header. A successful response acknowledges in-memory admission (32 pending updates per bot, 1 MiB per request). A full queue returns 503. A process crash may lose pending events and reset the duplicate cache. The bot task consumes the queue outside the HTTP request scope.

A second Linux protocol run exercised Webhook registration, unauthorized POST rejection and duplicate delivery through the actual Core router and standalone Runtime. Each simulated chat received one plugin response and one pipeline echo. Public HTTPS delivery from Zalo remains unverified.

## Acceptance on 2026-12-14

| Event or component | Receive | Send |
| --- | --- | --- |
| `message.received`, Source, Plain | plugin-e2e-protocol, private and group | Text reached both simulated chats. Source is metadata only. |
| At | unit, text matching the bot account name in a group | unit, visible text only |
| Image and mixed chains | unit, photo URL and caption | unit, ordered text and public image URLs via sendPhoto |
| Unknown | unit, unsupported content without text | not-supported, no native send method |
| AtAll, Voice, File, Quote, Face, Forward | not-supported as structured components in this integration. Stickers fall back to Unknown. | not-supported, no corresponding Bot API method mapped |

| API | Evidence |
| --- | --- |
| send_message | unit, 2,000-character splitting, preserved component order and all sent IDs in `raw.message_ids` |
| reply_message | plugin-e2e-protocol, original chat ID even when different from sender, no native quotes |
| reply_to_event | unit, recovered Pipeline replies use the saved chat ID and send without a native quote |
| call_platform_api / get_me | simulated Bot API identity via Core and unit dispatch |
| Other optional methods | not-supported, inherited SDK errors. No edit, deletion, group management or webhook management. |

The Linux protocol run used the `tests/e2e/utils/runner_runtime.py` fixtures, `python -m langbot_plugin.cli.__init__ rt` and `python main.py --standalone-runtime`. A disposable test copy pointed only the Zalo API origins at a loopback HTTP simulator. A QR exchange provisioned the simulated token. The packaged `e2e/agent-runner-qa/welcome` event processor logged two `message.received` events (Source and Plain) to the temporary `evidence.jsonl` and called `event_reply`. Each chat received the processor greeting and the QA pipeline echo. No destructive calls were made.

`tests/unit_tests/platform/test_zalo_eba_adapter.py` compares private and group text events, routing and reply results against the Telegram adapter. It also checks discovery, listener precedence, legacy delivery, bot filtering, duplicate suppression and shutdown. The live login endpoint returned a QR URL and the pending code 202. Real phone consent and plugin-e2e-ui / plugin-e2e-outbound remain blocked without an authorized account. Run `uv run python tests/e2e/live_zalo_eba_probe.py` with `ZALO_BOT_TOKEN` and no competing poller for an auxiliary live check. Add `--reply` only in a test chat. Records go to `data/temp/zalo_eba_probe.jsonl`.
