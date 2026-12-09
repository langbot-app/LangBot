# HTTP Bot unified adapter

The adapter in `pkg/platform/adapters/http_bot/` emits `message.received` for
private/group HTTP sessions and supports `send_message` and `reply_message`.
Other standard operations remain unsupported. Configuration and wire examples:
[HTTP Bot](../../platforms/http-bot.md). The unified adapter keeps the public `http_bot` ID. Saved
`http-bot-omni` IDs from prerelease builds also resolve to it.

The adapter reuses the frozen HTTP transport and its message-chain converter;
`event_converter.py` maps its inbound representation to EBA before dispatch.
`source_platform_object` carries the per-request activity opt-in through legacy
message views. No native callback object is passed into business logic.

The unified adapter owns inbound admission. It retains a key once it dispatches
the event. A busy sync session or full listener queue leaves the rejected
delivery eligible for retry with the same key.

Acceptance evidence for this change:
- Unit/policy boundary: progress opt-in, callback ordering, final-signal and
  answer-content isolation, bounded storage, cancellation and session isolation.
- HTTP protocol boundary tests: signed requests dispatch unified events; existing
  Agent file delivery and tenant-scoped reset cases run against this adapter.
- Real Core smoke: signed sync requests reach a workflow and return final replies
  for private/group sessions, with activity opt-in enabled and disabled.
- Real local HTTP callback transport: progress and final replies retain valid HMAC
  signatures, ordered sequences and distinct completion flags.
- Browser wizard regression: canonical HTTP adapter selection and signing secret
  configuration pass; frontend production build and unit suite pass.
- Full standalone Plugin Runtime/platform UI acceptance: unverified. The HTTP
  client has no bundled UI; protocol tests are not UI acceptance.
