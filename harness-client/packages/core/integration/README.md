# LangBot OAuth-over-HTS1 integration check

This check starts the actual LangBot `feat/harness` WebSocket and device-revoke
routes against an isolated in-memory SQLite database. It inserts a temporary
device-bound OAuth grant directly into that disposable database; no credentials
or test records are written to a shared or production instance.

From the LangBot checkout, with its frozen development dependencies installed,
and the sibling LangBot-Harness checkout on `agent/lang-714-client` with its
packages built and dependencies installed, run:

```sh
uv run --frozen python ../LangBot-Harness/packages/core/integration/run-langbot-oauth-ws.py
```

The Node test uses the real HTS1 WebSocket transport and verifies:

1. A grant pinned to Workspace A is rejected when Workspace B is presented in
   the encrypted OAuth authentication frame.
2. The valid OAuth frame opens a usable session; an encrypted message naming
   Workspace B receives `workspace_forbidden`.
3. Revoking the device through LangBot's bearer-authenticated HTTP route causes
   the next message on its already-open WebSocket session to be rejected.

Expected result: `PASS: OAuth HTS1 auth accepted; cross-Workspace frame denied; device revocation closed the next-message session`.
The fixture intentionally does not attach a running Bot, so `processor_forbidden`
on the valid-session probe is expected and confirms that authorization advanced
past OAuth/Workspace validation. This is transport/authz validation, not EBA
Runner registration or chat acceptance.
