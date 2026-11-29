# LangBot Harness client

The Web UI and Tauri application share the TypeScript protocol package in this
workspace. Build independently from the LangBot administration panel:

```sh
pnpm install --frozen-lockfile
pnpm --filter @langbot-harness/web build
pnpm --filter @langbot-harness/core test
```

The LangBot Core API remains on its existing port. The built static Web UI is
in `apps/web/dist`; Tauri uses that same build. The desktop icons are derived
from `web/src/app/assets/langbot-logo.webp` at the LangBot repository root.
Tauri uses the first PNG in `bundle.icon` for the Unix window, the ICO for the
Windows executable and NSIS installer, and the ICNS for the macOS bundle.

To smoke-test the desktop build, run `pnpm tauri build -- --locked` on the
target platform. Launch the newly installed app, check the launcher and window
branding, then shrink the window and scroll past the onboarding card. The
in-app logo and title should remain visible. With a trusted HTTPS instance and
a linked Space account, try **Authorize with Space** for Cloud and for a
Space-enabled self-hosted instance. The default browser should open; return to
the original window to choose a workspace. Repeat with cancellation and check
that no instance is added.

Source baseline: LangBot-Harness `38966c40be663a9ba702a717fb92ecc7f49fc840`,
with local client and build-hook updates. See `LICENSE` for the imported license.
