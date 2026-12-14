# QWPad WeCom employee adapter

QWPad uses one employee business token per adapter. The default endpoint is the QWPad HTTPS API. Open `/user/getLoginStatus` to check the session and `/events?format=unified` for cursor-based long polling. The adapter has no inbound network listener.

| Capability | Implementation |
| --- | --- |
| `message.received` | Private and group text, images, and voice with structured mentions. Ignores revoked messages, non-chat types, read receipts and messages sent by this employee. |
| `send_message` | Plain text and group mentions. Preserves decimal IDs, splits long text and checks the receipt before returning a message ID. |
| `reply_message` | Binds the reply to its own employee and chat. Uses the original QWPad anchor for quoted text when available. |
| Reconnect | Retains the last cursor and a bounded deduplication cache in memory. Filters messages older than startup. Stops on token rejection or an account identity change. |

LangBot's credential setup uses QWPad for Pad QR sign-in. Use `/user/getLoginStatus` to verify online presence and the employee VID. When the live endpoint is temporarily unavailable, `/token/login/status` can still identify the bound account. A binding check does not confirm online presence or provide a VID for starting event processing.

For an inbound message without a usable sender name, query `/contact/batchGetUserinfo` using the sending member's VID and cache the resulting display name per adapter. Session monitoring can use the same cache for visible historical conversations whose summaries lack a nickname. The lookup keeps session summaries and the user IDs used for routing unchanged.

Inbound images use QWPad's cloud download endpoint before becoming standard Image components. Inbound voice uses the original server message ID for QWPad transcription and falls back to a standard Voice component when the audio is available. Temporary failures produce a visible message in the existing chat route.

Validation uses sanitized synthetic unified events and mock QWPad responses. Real account acceptance covers sign-in, direct and group delivery, images, voice, and quote rendering. Media sending, video/file receiving, room management, and arbitrary API passthrough remain outside the current capabilities.
