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
   `pub_x25519`, `pub_ed25519`, and `expires_at` (Unix seconds, five minutes).
   It contains no access or refresh token. Verify the instance identity and
   use its returned public keys to authenticate HTS1.
4. With those same device keys, send HTS1 RPC `oauth.first_workspace` with
   `params: {workspace_uuid}` chosen from the list. Core checks live local
   account and workspace membership, then atomically activates the device
   and issues the regular workspace-scoped Harness tokens. A concurrent or
   later duplicate selection fails. An expired enrollment requires a fresh
   login. Use ordinary Harness refresh and workspace switching after activation.

The legacy registration-link route is separate. Neither a registration-link
token nor a WebUI access token is a Harness grant. Protect the password endpoint
with the same ingress rate limits and log redaction as Core login.

## Space exchange (proposed, disabled)

Space revision `a135f289d8067de502ee26528c161991b5571fc1` implements Core's
general `redirect-v1` exchange and a separate OIDC client configured for
`billing.gateway.admin`. Neither is a Harness client contract. Core must not
convert generic Space tokens, WebUI JWTs, personal access tokens, or email
claims into Harness grants. Keep `space_authorization: false` until there is
an agreed and verified Space issuer/client registration for Harness.

Proposed contract for approval by Space and Core maintainers:

- Core starts a server-side OAuth attempt for a specific instance and set of
  device public keys. Core stores one-time state, nonce, PKCE verifier, exact
  HTTPS callback, and a deadline; the browser only receives the authorization
  URL. Space authenticates the user and asks for Harness authorization.
- Space returns an authorization code and state to that registered Core
  callback. Core validates and consumes state and exchanges the code over TLS
  with the registered client identity, exact redirect URI, and S256 verifier.
  A Harness-specific identity token must carry `iss`, `aud`, `sub`, `nonce`,
  `iat`, and `exp`. Verify signature with the configured issuer's JWKS and check
  issuer, audience, expiry, and nonce; do not accept a client-supplied issuer.
- Core resolves the verified `(iss, sub)` to an already linked, active local
  account. For Cloud, this must use the authoritative account and workspace
  directory. Do not auto-link by email. Workspace permissions remain under
  Core's control. Only the same device, after proving possession of its keys,
  may receive the workspace list and redeem a one-time selection; revalidate
  membership at redemption. Do not return tokens to a browser callback URL.
