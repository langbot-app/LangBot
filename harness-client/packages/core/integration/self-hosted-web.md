# Self-hosted Web binding smoke

Use LangBot `feat/harness` at `300ecbe49` or later with an isolated database, a local test account with a password and no enrolled second factor, and a workspace the account can access. Serve the built Harness Web app over HTTPS. On LangBot set `harness.enabled: true`, `harness.instance_origin` to the LangBot HTTPS origin, and `harness.client_origin` to the Harness HTTPS origin. Both certificates must be trusted by the test browser.

```sh
pnpm install --frozen-lockfile
pnpm --dir apps/web build
```

Serve `apps/web/dist` and use a fresh Chromium profile. As a LangBot workspace administrator, issue two local-auth Harness registration links using `POST /api/v1/harness/registration-links` with `{"label":"Isolated LangBot","preferred_auth":"local"}` and the normal administrator session and workspace context. Keep the target workspace UUID handy.

1. Select **Self-hosted** and paste the first link. Confirm that the fingerprint is previewed without any registration request. Click **Cancel**; the lower-left instance menu still shows zero instances.
2. Paste the second link, enter the local account email and workspace ID, and submit an incorrect password. The page reports rejected credentials and the instance count stays zero. Correct the password and submit again without changing the link. The browser must not redeem the one-time link a second time.
3. On success, check that the instance is selected and the menu contains one entry. Click **Refresh session**. Check that a fresh handshake and RPC are sent and that the status reads **Encrypted session refreshed and ready.** The account credentials and tokens do not appear in the outer RPC envelopes.
4. Reload the page. The authorized instance remains listed, but the window has no active session: refresh and access tokens are intentionally memory-only. Token rotation in step 3 is distinct from page reload.

## Workspace discovery, switching and reload

Use a LangBot `feat/harness` revision that supports `workspace.list` and `workspace.select`. Set up three runnable workspaces: A (the local test account's initial workspace), B (the account has a viewer membership) and C (the account has no membership). The same account signs in through the real password grant, without a seeded Harness grant.

1. Bind the instance using A's UUID and open **Workspace & processor**. Confirm that only A and B are listed and A is shown as active.
2. Choose B and click **Switch workspace**. The active label changes only after the server issues a B-scoped grant. Open **Instance**, click **Refresh session**, and return to the workspace page. B is still active.
3. Reload. The binding remains, but the session and last workspace selection do not. Under **Workspace & processor**, enter the same email, password and an authorized workspace UUID. With A's UUID, A is active again. The browser uses the existing device key and does not request another registration link or redeem the original again.

Run the cross-language API smoke in the adjacent LangBot checkout to verify that direct selection of C and requests with an access token from another device are denied, and that B's grant does not include `agent.run`:

```sh
HARNESS_TS_RPC_TRANSPORT="$PWD/../LangBot-Harness/packages/core/dist/rpc-transport.js" \
  uv run --frozen pytest -q tests/integration/harness/test_http_rpc.py
```

The two new operations run inside authenticated HTS1 HTTP RPC. `workspace.list` takes `access_token` and returns `{workspace_uuid, workspaces: [{id, label}]}`; `workspace.select` takes `access_token` and `workspace_uuid` and returns the target workspace UUID and a new workspace-scoped grant. Both require `workspace.view` and match the token to the registered device and binding before checking live memberships. A pre-directory grant without `workspace.view` requires reauthentication. Switching replaces the grant in this window; it does not revoke grants in other windows.

## Agent discovery and text chat

With matching LangBot and Harness commits, open **Workspace & processor** after signing in. Choose a workspace with two authorized Agents and one restricted Agent that does not grant this account access. Verify only the two authorized Agents appear. Send a text message to each and verify each Agent's transcript stays separate. Change to a workspace where this account has only the viewer role: the prior chat closes and the selector reports no available Agents. Switch back and send again; the conversation is restored from browser history, but the transport opens a new encrypted socket.

For a repeatable Chromium run, build with `pnpm --dir apps/web build` and `pnpm --dir packages/core build` from Harness. Serve `apps/web/dist` at an HTTPS loopback origin using the certificate below (the test pins the certificates' SPKI hashes in Chromium). With Node.js 26, set these variables and run the acceptance from the adjacent LangBot checkout:

```sh
export HARNESS_WEB_ORIGIN=https://127.0.0.1:4179
export HARNESS_WEB_CERT=/path/to/web-preview-cert.pem
export HARNESS_PLAYWRIGHT=/path/to/node_modules/playwright-core/index.mjs
export HARNESS_CHROMIUM=/path/to/chromium
export HARNESS_WEB_SCREENSHOT="$PWD/harness-chat-runner.png"
export HARNESS_INSPECTOR_SCREENSHOT="$PWD/harness-inspector.png"
export HARNESS_ATTACHMENT_SCREENSHOT="$PWD/harness-attachments.png"
HARNESS_TS_TRANSPORT="$PWD/../LangBot-Harness/packages/core/dist/transport.js" \
HARNESS_TS_RPC_TRANSPORT="$PWD/../LangBot-Harness/packages/core/dist/rpc-transport.js" \
  uv run --frozen pytest -q \
    tests/e2e/test_local_runner_fake_provider.py::test_harness_processor_bots_run_local_agent
```

The test starts LangBot with a disposable SQLite database, enrolls a real local test account, and uses the SDK Plugin Runtime and official LocalAgent Runner with a deterministic model provider. It verifies four completed EBA runs, reads an actual execution in the Inspector, pages forward and back through its events, and checks that only the retained attachment appears in the Runner input. It holds one extra outbound browser frame to verify that switching workspaces closes an otherwise live socket. Unset `HARNESS_WEB_ORIGIN` to run the Node variant for direct authorization denials.

Space, browser 2FA handoff and reading the attachment bytes from inside the Runner are outside this smoke's scope.

## Fixed-upstream relay

To repeat the same browser scenario through a separate HTTPS relay, choose unused
loopback ports for LangBot and the relay. Example from the Harness checkout:

```sh
export HARNESS_E2E_INSTANCE_PORT=4180 HARNESS_E2E_RELAY_PORT=4181
export HARNESS_E2E_RELAY_SERVER="$PWD/packages/relay/server.ts"
VITE_HARNESS_RELAY_INSTANCE_ORIGIN="https://127.0.0.1:$HARNESS_E2E_INSTANCE_PORT" \
VITE_HARNESS_RELAY_ORIGIN="https://127.0.0.1:$HARNESS_E2E_RELAY_PORT" \
  pnpm --dir apps/web build
pnpm --dir packages/core build
```

Serve that build and run the Chromium command above with all three
`HARNESS_E2E_*` values still exported. The test starts the relay using the
disposable fixture certificate, checks registration and enrollment went direct,
and checks all HTTP RPC and chat connections used the relay. The accepted
scenario requires the relay's fixed HTTPS upstream to be the same LangBot
instance. This does not test a public relay deployment or Tauri native networking.
