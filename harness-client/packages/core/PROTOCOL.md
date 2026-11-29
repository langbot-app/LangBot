# HTS1 client wire contract (proposal for backend parity)

The client uses the existing HTS1 suite and shared test vectors in
`test/protocol-vectors.json`.

## Handshake

1. Server sends `HS1 { v, kid, e_h, ts, nonce_s, sig_h }`. `e_h` and keys are
   base64; `ts` is Unix seconds. `sig_h` is Ed25519 over the UTF-8 bytes of
   `HTS1/HS1\n{v}\n{kid}\n{ts}\n{nonce_s}\n{e_h}`. The client checks the
   pinned signing key, a ±60s timestamp, and a per-instance nonce replay set.
2. Client sends `HS2 { v, e_c, sig_c, confirm }`. The client signature covers
   `HTS1/HS2\n` followed by the HS1 transcript, `\n`, and `e_c`.
3. Both sides derive keys from the concatenation, in order, of
   `X25519(e_c,e_h) || X25519(e_c,S_core) || X25519(S_harness,e_h)`;
   the HKDF transcript is the HS1 transcript followed by `\n{e_c}`. `confirm`
   is base64 HMAC-SHA256 with `k_confirm` over
   `langbot-harness-hts1 || full_transcript`.

The original draft's statement that `sig_h` covers `e_c` cannot be implemented
with server-first HS1 because the server has not received `e_c` yet. This
two-flight contract signs the available HS1 fields with the pinned server key,
then binds `e_c` in the client signature and key confirmation. Backend
implementation must use this exact transcript or publish an agreed vector
before interoperability is claimed.

LangBot `feat/harness` adopted this server-first flow in `d4edcf4cf`.
Older builds that send `type: "challenge"` and wait for `hello` must be
upgraded; the client reports `unsupported_legacy_hts1_handshake` without
sending any data or falling back to the previous draft.

## Encrypted WebSocket frame

Frames are `{ v: 1, kid, seq, kind: "ws", box }`. `seq` is an unsigned 64-bit
decimal **string** so JavaScript does not round values above `2^53-1`; `box` is
base64 XChaCha20-Poly1305. Client→host uses `k_c2h`, host→client uses `k_h2c`.
Receive sequence numbers are authenticated before they advance the 1024-frame
sliding replay window.

The decrypted message request carries `processor_uuid`, `processor_kind`,
`workspace_uuid`, `conversation_id`, `message_id`, and `content`. The client
binds each transport to `(instance, account, workspace, processor)` and refuses
to send with a different selection; a processor switch therefore requires a
new conversation scope and a fresh transport/session.

### Chat account authentication

On every fresh connection (including reconnect), the first encrypted payload
is `{type: "authenticate", workspace_uuid, auth: {kind: "oauth", token}}` for
Harness grants. A temporary `user_token` compatibility mode remains available
only when explicitly requested by older callers. The transport waits for an encrypted `{type: "authenticated", account_uuid,
workspace_uuid, csrf_token}` and checks that the account and workspace match
the selection. Subsequent chat requests carry `csrf_token`, `ts` (Unix
seconds), and `nonce` (stable message ID across a local send retry). They do
not repeat the account token. A local send retry is not a guarantee of
server-side idempotency or delivery.

`createBoundChatTransport` builds the direct WSS endpoint from a saved
registration pin, using `harness_id` and `device_kid` as the WebSocket query.
It requires an already-enrolled device key pair and an account token provider.
Registration link redemption does not grant account or workspace access. The
bound-chat factory defaults to OAuth authentication; its token provider should
be the `WorkspaceOAuthSession.accessToken` method after RPC login and workspace
authorization.

`generateDeviceKeys` creates non-extractable X25519 and Ed25519 private keys
in Web Crypto. Only the matching raw base64 public keys are returned in
`publicKeys`. After enrollment, `BrowserDeviceKeys` stores private `CryptoKey`
handles in IndexedDB, keyed by `(instance_uuid, harness_id, device_kid)`.
It does not register a device or store account credentials.

`WorkspaceOAuthSession` owns one binding/device/workspace grant in memory. It
expects an `EncryptedHarnessRpc` implementation: credentials and OAuth tokens
are passed only in the inner HTS1 envelope, never in transport headers. Password
grant includes the pinned binding ID; API calls pin `X-Workspace-Id` to the
selected workspace. Access-token refresh is single-flight and failed rotation
is never retried with the old refresh token. The controller does not persist
credentials; callers must close it on logout or when switching identity.

This is the OAuth client state machine, not yet the production RPC transport or
completed login integration. Backend handoff, OAuth-wrapped RPC, processor
authorization and EBA WS contract must be present before the session is usable
against a production LangBot instance.

## Encrypted HTTP RPC (v1 contract)

This section is the proposed v1 contract for login and workspace authorization,
recorded for both implementations to adopt.
It reuses the HTS1 suite and HS1/HS2 definitions above; it does not introduce a
second cipher or send credentials in URLs, headers, or plaintext HTTP bodies.
Every RPC call uses a fresh handshake and a one-request session. Clients must
not reuse ephemeral keys, challenges, or directional keys between calls.

### Handshake and request

1. `POST /api/v1/harness/rpc/handshake`, JSON
   `{ "v": 1, "harness_id": "<binding-or-pending-enrollment-id>",
   "device_kid": "<registered-device-key-id>", "pinned_kid": "<saved-instance-kid>" }`.
2. The server looks up the pinned device key for this exact Harness ID and
   device key ID, requires the requested `pinned_kid` to be currently accepted,
   then returns `{ "v": 1, "hs1": { ...HS1 fields... } }`. `HS1.kid` must
   equal `pinned_kid`.
   The challenge is server-side, single-use, expires after 60 seconds, and is
   bound to the Harness ID, device ID, HS1 nonce, and this RPC endpoint. Unknown
   or revoked devices do not receive an HS1 challenge.
3. The client verifies HS1 as specified above, computes HS2 and session keys,
   then sends `POST /api/v1/harness/rpc` with JSON:
   ```json
   {
      "v": 1,
      "harness_id": "<same id>",
      "device_kid": "<same device key id>",
      "pinned_kid": "<same pin kid>",
     "nonce_s": "<HS1 nonce_s>",
     "hs2": { "v": 1, "e_c": "<base64>", "sig_c": "<base64>", "confirm": "<base64>" },
     "frame": { "v": 1, "kid": "<HS1 kid>", "seq": "0", "kind": "rpc", "box": "<base64>" }
   }
   ```
   The `box` is XChaCha20-Poly1305 of UTF-8 JSON for
   `{ "v": 1, "id": "<request id>", "method": "<method>", "params": {} }`,
   sealed with `k_c2h` and sequence zero. JSON uses UTF-8; implementations must
   preserve the exact serialized bytes passed to encryption. There is exactly
   one request frame per handshake.

The server atomically consumes the matching challenge before dispatch. It
verifies HS2 signature and confirmation, decrypts the request, and checks that
the challenge's Harness ID, device, and `pinned_kid` still match active
persistence records.
The registration-link redemption path may use a pending enrollment only for
the enrollment/device-registration methods; OAuth login requires the exact
pending enrollment device, and creates the durable binding only after account
authentication and Workspace authorization succeed. All later RPCs require an
active binding and an unrevoked device/grant. Device revocation and refresh
rotation are rechecked against persistence for every call. The access token and
refresh token are returned only inside the encrypted RPC response.

### Response and failures

After a valid HS2, the server returns HTTP 200 with an encrypted frame using
`k_h2c`, sequence zero, `kind: "rpc"`, and the same `kid`. The decrypted
response is `{ "v": 1, "id": "<request id>", "ok": true,
"result": {} }` or `{ "v": 1, "id": "<request id>", "ok": false,
"error": { "code": "<stable code>" } }`. Application failures (including
bad credentials, invalid/reused refresh tokens, 2FA-required, and forbidden
Workspace) are encrypted and use HTTP 200, so OAuth details are not exposed by
HTTP status or plaintext response bodies.

Before a session is established, malformed JSON/envelopes, unknown/revoked
devices, expired/consumed challenges, invalid HS2, and invalid outer binding
are ordinary HTTP 4xx errors with a minimal JSON `{ "code": "..." }`; no
credential-bearing request has been accepted at that stage. Stable error codes
are `invalid_request`, `invalid_device`, `invalid_hs2`, `invalid_grant`,
`refresh_token_reuse`, `interaction_required`, `workspace_forbidden`, and
`insufficient_scope`. A client must never retry a failed refresh with the same
refresh token.

### Initial method and idempotency rules

- `oauth.password`: `{ email, password, workspace_uuid }`, only for a pending
  enrollment. Password is encrypted in `box`; the server returns an OAuth
  session only after credentials and active Workspace membership are verified.
- `oauth.refresh`: `{ refresh_token }`; rotates once, binds the new grant to
  the same account, Workspace, binding, and device, and revokes the grant family
  if a rotated token is reused.
- `oauth.handoff.poll`: `{ handoff_ticket }`; polling is over encrypted RPC.
  Browser handoff completion is tied to the same pending enrollment/device;
  cancellation or failed authentication must not create a durable binding.
- `workspace.list` / `workspace.select`: return only active memberships and select a Workspace, bound to the current account, binding, and device.
- `monitoring.execution.detail`: read a bounded Inspector trace for an Agent run in an authorized Harness processor conversation. Params: `access_token`, `workspace_uuid`, `processor_uuid`, `conversation_id`, `execution_id`; optional `section`, `offset`, `limit`. Non-owned or unavailable runs return `execution_not_found` without revealing existence.
- `workspace.call`: `{ method, path, query, headers, body, access_token }` for
  authorized Workspace API operations. This adapter may accept an access token
  from the caller, but it is carried only inside the encrypted params; the
  server must enforce the grant's Workspace and scope before dispatch.

### Signed device enrollment receipt

`device.enroll` is a post-authorization HTS1 RPC with exactly
`{ access_token, workspace_uuid }`. Bootstrap still supplies the registered
static public keys before HS1/HS2. HS2 proves possession; the access token must
then resolve to a live Harness grant for that exact binding, device and selected
workspace, with effective `workspace.view`. Unclaimed devices, ordinary browser
account tokens and grants for different devices or workspaces cannot obtain a
receipt. The call does not create devices, issue tokens or add scopes.

The encrypted result is `{ metadata, signature }`. `metadata` is the ordered
array `["HTS1-device-enroll-v1", instance_uuid, pinned_kid, harness_id, device_id,
device_kid, x25519_pub, ed25519_pub, workspace_uuid]`. `signature` is padded
standard Base64 of the Ed25519 signature over the UTF-8 JSON array (no whitespace
between values), using the instance signing key of this HTS1 channel. Client
compares every value with its local expectation and verifies under its pin.
The receipt is not a credential, an offline membership assertion, or a lookup key.
Direct enrollment responses advertise `device_enroll: 1`; clients that see it
require a valid receipt before saving the local binding. Older Core responses
without that field retain the existing encrypted first-workspace flow.

The receiving instance resolves `(harness_id, device_kid)` only through its own
non-revoked device and consumed, non-revoked enrollment record; claimed devices
also require an active binding. Unclaimed direct devices are eligible only while
their pending enrollment is live. Link-based password/TOTP/handoff retain their
existing bootstrap policy. The selector identifies keys only; it does not
authorize account actions. The HTS1 handshake and existing vectors are unchanged.

Each `id` is unique per client call. A repeated RPC envelope or consumed HS1
challenge is rejected; clients must not retry a request by replaying its HS2
or frame. A user retry starts a new handshake. The OAuth method layer must
ensure refresh rotation commits revocation before reporting
`refresh_token_reuse`.

The shared wire-shape vectors are in `test/protocol-vectors.json` under
`http_rpc`. The existing HS1 transcript and the vector's `rpc` frame fields are
inputs to both TS and Python implementations; production interoperability is
not claimed until both sides add and pass matching cryptographic vectors and
real-route tests. `WorkspaceOAuthSession` currently models the earlier
`/oauth/token` application shape; the production adapter must map its methods
to `oauth.password`/`oauth.refresh` in this encrypted RPC envelope (or update
the session API in the same change) before claiming conformance.

## Instance-level server key rotation (v1 client/server contract)

The instance identity key is shared by every Harness binding on one LangBot
instance. Rotation requires instance-administrator authority; owning a binding
is not sufficient. There are two modes: planned rotation for a key still
considered trustworthy, and emergency retirement under whitepaper §10.6 for
suspected compromise. Device acknowledgements apply only to planned rotation.

### Planned rotation

Only one planned rotation may be pending at a time; a second planned rotation
returns `rotation_pending` until the old key is retired. This prevents an
offline device from requiring a chain the server has discarded.

The signed transition fields are `v`, `rotation_id`, `instance_uuid`, canonical
`base_url`, `old_kid`, `new_kid`, `pub_x25519`, `pub_ed25519`, and integer
`created_at`. `base_url` is the normalized HTTPS origin (lowercase scheme and
host, default port omitted, no userinfo/path/query/fragment). Public keys are
canonical standard Base64 encoding of exactly 32 bytes. The old Ed25519 private
key signs this exact UTF-8 transcript:

```
HTS1/KEY-ROTATION\n{v}\n{rotation_id}\n{instance_uuid}\n{base_url}\n{old_kid}\n{new_kid}\n{pub_x25519}\n{pub_ed25519}\n{created_at}
```

A client's registration record stores the instance UUID, canonical base URL,
current `kid`, and pinned X25519 and Ed25519 public keys. Each HTTP HTS1
handshake request and RPC envelope includes `pinned_kid`, which MUST equal that
stored `kid`; `HS1.kid` MUST equal the requested `pinned_kid`. No transition in
an outer handshake response can authorize a pin update. For a planned update,
the client verifies the transcript with the old pinned Ed25519 key, matches
`old_kid`, instance UUID, and canonical base URL to its saved record, and
validates both new public keys. The old signature proves continuity only; it
cannot prove the old key is uncompromised. Before replacing a pin, the client
also requires independent authorization of the exact new pin: either a match
to the instance UUID, canonical origin, `kid` and fingerprint obtained from
the administrator through a separately trusted channel and explicitly
confirmed by the user, or proof from an
independent management trust anchor provisioned before rotation. Without that
authorization, leave the pin unchanged and show that verification is required.
The fingerprint uses the registration format: SHA-256 of the decoded X25519
public key followed by the decoded Ed25519 public key.

During migration, the server retains old and new keys and accepts both `kid`s.
The client obtains a pending transition on the old pin by opening a normal
one-shot HTS1 RPC session and calling `instance.key_rotation.get`; the signed
transition `{ fields: <transition>, sig_old: <base64> }` is returned inside the
encrypted RPC result. This method is available to that authenticated device
while its binding remains active. The
client verifies and persists the transition before creating any new-key session.
After persisting the verified pin, the client opens an HTS1 session using
`new_kid` and sends encrypted RPC `instance.key_rotation.ack` with
`{ rotation_id, new_kid }`. Both handshake and RPC envelopes name
`pinned_kid: new_kid`; the server derives the acknowledging device from the
authenticated enrollment and accepts the acknowledgement only on a session
whose HS1 was signed by the new key. Acknowledgements are unique per device and
rotation. Every non-revoked device in every non-revoked binding for the instance
must acknowledge before the server rejects `old_kid`. Revoking a device or its
binding removes its devices from the required set. Offline devices therefore
keep the old key valid for all bindings. Once all required devices acknowledge,
the server atomically retires the old key; subsequent requests naming it fail
with `key_retired`. A stale client must re-enroll or use an explicit
administrative recovery flow; the server never silently replaces the pin.

On self-hosted LangBot, an instance operator uses the direct HTTPS
`POST /api/v1/harness/instance/key-rotation` endpoint with a JSON body
`{"mode":"planned","kid":"<current kid>"}` and an `Authorization: Bearer`
header containing the host-configured `LANGBOT_HARNESS_ROTATION_TOKEN`. Use a
separately generated high-entropy secret (at least 32 characters); the route
is disabled without it and is not exposed by the Harness relay. A Workspace
role or Harness grant is not sufficient. The response is the instance-wide
signed transition, not private key material or permission to update a pin.
`instance.key_rotation.get` returns `null` when no transition is pending on
the selected pin. `instance.key_rotation.ack` reports `acknowledged` and
`retired`. New WebSocket clients send `pinned_kid` alongside their binding and
device selectors. The shared transcript vector is in
`test/protocol-vectors.json` under `key_rotation`.

### Emergency retirement (§10.6)

An explicit, separately authenticated instance-admin operation retires a
suspected key immediately, even when a planned rotation is pending. Commit
the retirement and invalidate any pending transition authorized by the
suspected key in the same transaction. Do not wait for any ACK or grace
period. If a replacement was not independently verified as safe, provision
fresh keys; if that fails, keep the suspect key retired and fail closed.
The same direct operator route accepts `mode: "emergency"` and the suspect
`kid`. During overlap it conservatively retires both serving keys and returns
a fresh unsigned pin and fingerprint for delivery over a separate trusted
channel. The operation can be retried with the retired `kid` if provisioning
failed and no serving key exists.

From the retirement commit onward, the server rejects the retired `kid` on
new WS and RPC handshakes and invalidates outstanding RPC challenges issued
under it. Check retirement again before dispatch so an HS1 issued earlier
cannot authorize a later RPC. Disconnect existing WS sessions using that key
across all workers, including idle ones, without waiting for the next client
message. Frame dispatch and streaming replies must also check retirement so
delivery of the close event is not the security boundary. These rules apply
across all bindings of the instance.
LangBot checks retirement against the shared database at the transport
boundary and checks idle sockets every 500 ms (plus database/scheduling time).

Clients must stop using a known-retired pin and present a recovery-required
state. They must not adopt a replacement on the strength of the retired key's
signature, an old HTS1 session, or an error response. Recover only through
independent verification of the replacement for this instance, as described
above. A disconnected or offline client cannot infer compromise from a
signature that still verifies; that is why independent authorization is
required before pin replacement even in the planned flow.

### Two-binding release acceptance

Use two distinct devices and bindings A and B on one instance, exercising the
real WS and RPC routes with the TS client. Run each scenario on a fresh setup:

1. **Planned:** migrate A and acknowledge on the new pin while B is offline.
   Verify B can reconnect using the old pin. An ACK on an old-pin session
   must be rejected. Independently verify B's new pin, migrate B and ACK over
   the new session. Both clients must reconnect on the new pin; the old `kid`
   now fails.
2. **Emergency during overlap:** migrate A while withholding B's ACK. Open
   an idle old-key WS for B and leave an old-key RPC challenge outstanding.
   Pause B's migration and trigger emergency retirement as instance admin.
   Without sending any further WS frame, observe the old
   session close; reject the outstanding challenge and new old-key handshake
   attempts, including when B returns. Where multiple workers serve the
   instance, issue the admin operation and hold the socket on different
   workers. Check that A can reconnect if its new pin was independently
   authorized and that key was retained.
3. **Trust failure and recovery:** use a controlled fixture with a correctly
   signed transition from the retired key to an independently unverified pin,
   including for B before it learns of retirement. The client must not write
   the unverified pin or attempt an authenticated session with it. Also reject
   a mismatched fingerprint. After independently verifying the legitimate
   replacement, B can reconnect with it; old-key requests remain rejected.

These are release criteria; the emergency route, cross-worker disconnect and
two-binding interoperability are not established by the transcript vector.

`ChatSession` checks the final reply's processor and conversation IDs, plus
its workspace and request ID when supplied. LangBot `e9d18e4c4` does not send
`workspace_uuid`, `message_id`, or `in_reply_to`. For this contract the
session allows one turn per authenticated connection and retires the socket
at the first final reply, server error, or timeout. That isolates delayed
replies from future turns. Replies without an ID receive a local ID; the
conversation ID is unchanged on the next connection. Multi-reply turns are
not supported by this compatibility flow. Device enrollment and encrypted
account login/RPC still require backend support; there is no plaintext
credential fallback.
