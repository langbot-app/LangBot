# Shared Web/Tauri instance pin rotation acceptance

Web and Tauri share `apps/web/src/screen.tsx`, the Core key-rotation verifier,
IndexedDB registry and HTS1 RPC. Planned transitions are signature-checked
against the stored Ed25519 pin, then independently authorized against the
operator-supplied exact instance/origin/kid/fingerprint. Only then is the new
pin atomically persisted; the same enrolled device connects with the new pin
and acknowledges. The UI never treats an old-key signature as independent
trust. A `key_retired` response is persisted as a recovery lock. Recovery
requires a separately conveyed operator JSON pin with both public keys and its
fingerprint, and a successful new-key HTS1 probe before clearing the lock.

## Isolated browser acceptance

Use the LangBot `feat/harness` server and Harness changes, Node.js 26, and an
isolated temporary SQLite database/local test account. Build Core and Web and
serve `apps/web/dist` from trusted loopback HTTPS. Configure `HARNESS_ROTATION_BROWSER=1`
to enable the integration fixture's separate test-only operator secret. The
test browser then:

1. Binds a real device, creates a server-side planned rotation, and reads the
   encrypted transition through pinned HTS1. It supplies a wrong fingerprint,
   confirms IndexedDB still holds the old pin, then supplies the exact pin
   obtained from the test operator response and checks that the browser
   reconnects on the new `pinned_kid` and the device ACK retires the old pin.
2. Reloads and confirms the new pin is durable. It then triggers emergency
   retirement, verifies old-pin rejection/recovery lock, rejects an altered
   origin, and recovers only with the replacement pin and fingerprint from the
   independent operator response. A new chat run proves WSS uses the new pin.
3. Captures screenshots at the unverified-pin, planned-rotation, retired and
   recovered states via `HARNESS_ROTATION_SCREENSHOTS=/path/prefix`.

The browser flow is appended to `tests/e2e/harness-runner-web.mjs` and is run by
`tests/e2e/test_local_runner_fake_provider.py::test_harness_processor_bots_run_local_agent`.
For real usage, unset `HARNESS_ROTATION_BROWSER`; an administrator delivers
the operator JSON out-of-band and the browser validates it locally. The
administrative rotation route itself is not exposed through the Web UI.
