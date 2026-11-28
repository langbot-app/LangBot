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

Source baseline: LangBot-Harness `38966c40be663a9ba702a717fb92ecc7f49fc840`,
with local client and build-hook updates. See `LICENSE` for the imported license.
