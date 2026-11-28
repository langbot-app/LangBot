# Self-hosted browser 2FA

The shared client displays a link only after the pinned HTS1 password response
requires a browser handoff and supplies a ticket. The link must be a same-origin
HTTPS `/oauth/handoff?ticket=…` URL. The client does not collect TOTP or recovery
codes and sends no grant credentials to the authorization tab. A completed
browser approval alone does not save an instance: the existing enrollment is
only saved locally after the encrypted poll returns a usable grant.

## Core integration contract

- `oauth.password` returns an encrypted error `interaction_required` with
  `details.handoff_ticket`, `details.handoff_url`, and integer
  `details.expires_in` (1–300 seconds). `Hts1HttpRpcTransport` presents this to
  `WorkspaceOAuthSession` as `428 totp_required`.
- Browser approval must not itself activate an enrollment or issue a Harness
  grant. The existing `pkg/oauth` grant path is not the grant resolver used by
  production Harness WSS.
- Only the original device's pinned HTS1 `oauth.handoff.poll` can redeem an
  approved ticket. Its only parameter is `handoff_ticket`; the server must take
  instance/binding/device from the verified transport and account/Workspace
  from the ticket. Before approval it returns `authorization_pending`. After
  approval the one-time redemption must use the live Harness grant and create
  the binding atomically. Expiry or abandonment must never activate a binding.

## Reproduce in a browser

```bash
pnpm --dir packages/core test
pnpm --dir apps/web build
```

Serve `apps/web/dist` over trusted HTTPS. Configure an isolated LangBot to
allow that client origin (see [Self-hosted Web](self-hosted-web.md)). Enroll
TOTP on a test account and use a fresh instance binding link. In Chromium,
choose **Self-hosted**, paste the link, enter the account, password, and
Workspace, then select **Sign in and bind**.

LangBot `b2dc190ce` requires TOTP but supplies no handoff ticket, so Harness
shows an authorization-unavailable error and no instance is added. With a Core
implementing the contract above, the acceptance cases are: approve with a valid
TOTP code in the authorization tab and verify the instance and WSS; cancel
before approval; leave the ticket unused until expiry. For the latter two, check
after reload that there is no saved instance and in the server database that
there is no activated binding or grant for that enrollment.
