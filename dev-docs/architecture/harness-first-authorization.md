# Harness first-instance authorization

## Self-hosted password flow (implemented)

1. Fetch `GET /api/v1/harness/instance` over verified HTTPS. Require
   `data.capabilities.direct_password_enrollment`, `protocol: HTS1`, and a
   `data.base_url` matching the entered HTTPS origin. Do not forward credentials
   across redirects. If this is a known instance, compare its saved UUID and
   HTS1 key; do not silently replace an existing pin.
2. Generate device X25519 and Ed25519 key pairs. Send
   `POST /api/v1/harness/instance/password-enrollment` to the same origin with
   `instance_uuid`, `email`, `password`, `device_kid`, `x25519_pub`, and
   `ed25519_pub`. Public keys are standard base64 of raw 32-byte keys. If the
   server returns `401 totp_required`, repeat with `totp_code`. Keep the
   password and second factor out of persistent client storage and logs.
3. A successful response has `data.workspaces` containing only authorized
   `{uuid, name, role}` entries. If empty, nothing is enrolled. Otherwise the
   response includes `harness_id`, `instance_uuid`, `base_url`, `kid`,
   `pub_x25519`, `pub_ed25519`, `device_id`, `device_kid`, and `expires_at` (Unix seconds, five minutes).
   It contains no access or refresh token. Verify the instance identity and
   use its returned public keys to authenticate HTS1.
4. With those same device keys, send HTS1 RPC `oauth.first_workspace` with
   `params: {workspace_uuid}` chosen from the list. Core checks live local
   account and workspace membership, then atomically activates the device
   and issues the regular workspace-scoped Harness tokens. A concurrent or
   later duplicate selection fails. An expired enrollment requires a fresh
   login. On Core advertising `device_enroll: 1`, the client verifies a signed
   device receipt in a second encrypted RPC before storing local keys and the
   binding; see `harness-client/packages/core/PROTOCOL.md`. Use ordinary Harness
   refresh and workspace switching after activation.

The legacy registration-link route is separate. Neither a registration-link
token nor a WebUI access token is a Harness grant. Protect the password endpoint
with the same ingress rate limits and log redaction as Core login.

## Space exchange (self-hosted, opt-in)

Space revision `a135f289d8067de502ee26528c161991b5571fc1` implements Core's
`redirect-v1` code contract. Self-hosted Core's opt-in
`harness.space_authorization` uses that redirect-bound, one-time authorization
code, then retrieves the authenticated Space account UUID over fixed HTTPS
Space endpoints. It accepts only accounts already linked to an active local
Core account; it does not link by email. Space's Billing OIDC is not involved.

1. `POST /api/v1/harness/space/start` receives `instance_uuid`, `device_kid`,
   and raw public keys (base64). It returns a 10-minute `attempt_id`, opaque
   `poll_token`, and one-time `browser_url`. Do not log or persist the launch
   URL or poll token. The browser URL is same-instance HTTPS only.
2. The instance consumes the URL's one-time launch secret and redirects to
   `https://space.langbot.app/auth/authorize` with the exact instance callback
   (`/auth/space/callback`), random `harness_` state, and `code_contract=redirect-v1`.
   It sets an HttpOnly, Secure, SameSite=Lax host cookie. Space authenticates
   the user and redirects with its v4 authorization code and state.
3. The callback page POSTs `{state, code}` to the same-instance
   `/api/v1/harness/space/callback`. Core atomically consumes the state/cookie,
   exchanges the v4 code using the exact redirect URI and instance UUID, then
   obtains the Space subject from `/api/v1/accounts/me` over TLS. It maps only
   the already-linked Space UUID to the active local Account.
4. `POST /api/v1/harness/space/poll` requires both attempt ID and poll token.
   Once approved it returns the authorized workspaces and five-minute
   device-bound enrollment identity. The client selects a returned workspace
   with HTS1 `oauth.first_workspace`, exactly as in the password flow; membership
   is checked again at token issuance. OAuth/browser callback responses never
   contain Harness access tokens.

Enable with `harness.space_authorization: true` only on a self-hosted instance
with a valid Space account binding. Instance metadata advertises the capability
only when enabled.

## Verified Cloud

Set `harness.enabled` and configure `instance_origin` to the exact origin of
Space's `CLOUD_V2_CORE_PUBLIC_URL`. Verified Cloud advertises `kind: cloud`,
Space authorization, and no password enrollment. Clients use the same
start/authorize/callback/poll and `oauth.first_workspace` sequence above.
The existing Space contract binds codes for this official callback to the
Cloud instance and a Workspace. Without a Space launch grant this is the
account's personal Workspace; authorization does not enumerate or authorize
other Cloud workspaces. The Cloud entry verifies `https://cloud.langbot.app` by
default, requires `kind: cloud` and `space_authorization`, and opens the returned
browser URL in the desktop system browser. For an approved Cloud test deployment
only, set `VITE_HARNESS_CLOUD_ORIGIN` at build time to the exact trusted HTTPS
origin configured with Space. The Cloud route has no instance-address, password,
or registration-link prompt.

Core requires a Cloud-bound result, resolves the authenticated Space Account
against the verified Directory, and lists only the bound Workspace when the
Account and membership are active. First token issuance and refresh recheck
the Directory, and the enrollment can be redeemed only for that Workspace.
Cloud access tokens and refresh tokens cannot switch Workspaces. The Space
bearer remains server-side. No Space repository change is required for the
personal Workspace flow.

### Team Workspace authorization gap

Core stores the Space-approved workspace in `space_workspace_uuid` for the
pending enrollment and finalized binding. `issuer_workspace_uuid` controls
management ownership. Cloud checks the Space workspace against the grant on
access and refresh; self-hosted grants follow live account membership, not the
issuer. Migration `0068_harness_space_workspace` backfills only historical
Cloud Space enrollments and their matching bindings.

At Space revision `a135f289`, `GET /api/v1/cloud/v2/workspaces` lists
memberships but does not authorize Harness. `POST /api/v1/cloud/v2/workspaces/:workspace_uuid/launch`
returns a signed `workspace.launch` assertion for the Cloud WebUI callback;
it does not issue a Harness-bound `redirect-v1` code. `POST /api/v1/accounts/oauth/authorize`
can consume a `launch_grant`, but that revision has no route issuing
one for a pending Harness attempt. Supplying no grant authorizes the personal
Workspace only.

What is missing is a Space-side team selection/consent step for the active
Harness flow. It must check live membership and authorize exactly one selected
Workspace for the signed-in Space account, intended Cloud instance, exact
registered callback, and pending Harness authorization context. The exchange
must return that Workspace under `cloud_workspace_uuid`, with one-time,
short-lived authorization semantics. Core and the client already handle a
single Space-authorized Workspace without distinguishing personal from team.
Directory projection still verifies membership, but cannot expand the grant.
