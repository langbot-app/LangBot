# LangBot Desktop (beta)

A small tray app that installs and runs LangBot on a personal computer (Windows and macOS). It is the try-it-yourself entry point; bots that need to stay online around the clock belong on [LangBot Cloud](https://cloud.langbot.app), and the app says so in its panel and tray menu.

## How it works

```
LangBot Desktop (Tauri v2, system WebView)
├── control panel (React, this directory's src/)
├── tray menu: open panel / open LangBot / start / stop / settings / check for updates / Cloud / quit
└── lbctl sidecar (bundled release binary)
      └── lbctl native driver: uv + managed Python 3.12 + venv + `langbot` from PyPI
            └── LangBot Core :5300 (web UI + API), Plugin Runtime, Box (host backend)
```

- The app never re-implements deployment. Every lifecycle action runs `lbctl <install|start|stop|restart|upgrade> --dir <instance> --output json`; stderr step lines (`✓ Download uv 3.8s`) drive the install progress view.
- Core cannot be frozen into one executable: it starts the Plugin Runtime, Box and plugin workers with `sys.executable`, and plugins get their own pip venvs. lbctl's native driver provides a real interpreter instead.
- Instance: lbctl instance `desktop` at `~/.langbot/instances/desktop` (`%LOCALAPPDATA%\LangBot\instances\desktop` on Windows; `LANGBOT_HOME` overrides). It is separate from a `default` instance installed with lbctl directly.
- Ports: the first free port from 5300 (web/API) and from 5401 (plugin debug) at install time.
- Lifecycle: after install the app disables lbctl's autostart (LaunchAgent / login item), so LangBot runs while the app runs. Opening the app starts an installed instance; closing the panel keeps it in the tray; "Quit" stops LangBot and exits.
- "Open LangBot" opens the local web UI in a separate app window. That window loads `http://127.0.0.1:<port>` and has no Tauri IPC permissions (see `src-tauri/capabilities/default.json`).

## Runtime settings

The gear icon (or the tray's "Runtime settings") opens a settings page:

| Setting | Stored in | Applied by |
| --- | --- | --- |
| HTTP/HTTPS proxy, webhook base URL, GitHub mirrors, tool call timeout, Box mode (this computer / Docker / off) | `data/config.yaml` keys `proxy.*`, `api.webhook_prefix`, `plugin.github_mirror.enabled`, `plugin.tool_call_timeout_seconds`, `box.enabled` / `box.backend` | `lbctl sysconfig set` (keeps the file layout, reports env overrides) |
| Environment variables | `settings.json` in the app config directory | passed to every lbctl call; lbctl's process-mode runner (macOS/Windows with autostart off) hands them to Core, Plugin Runtime and Box |

Saving while LangBot runs restarts it. Anything else: "Open config.yaml". Not editable here yet: the HTTP port and the plugin PyPI index (both live in lbctl's deployment record and are re-applied as environment variables on every start).

## Updates

The app looks for two kinds of updates: a newer launcher (LangBot Desktop itself) and a newer LangBot release. With "Check for updates automatically" on (the default, Settings → Updates), it checks about 20 seconds after launch and every 6 hours while it stays open; Settings and the tray menu have "Check for updates" for a check on demand. A check only reports: the panel shows an offer with "Update now" / "Later" ("Later" hides that version until a newer one appears), and nothing installs on its own. Code: `src-tauri/src/updates.rs`, `src/Updates.tsx`.

| | How it is found | How it is installed |
| --- | --- | --- |
| LangBot | `lbctl upgrade --dry-run` (the release an upgrade would install) | `lbctl upgrade --yes --verbose`. The panel groups lbctl's 13 steps into five stages: check, download and install the new version (LangBot keeps running), stop and back up data, start, health check. On failure lbctl restores the previous version and data. |
| Launcher | The Tauri updater (`tauri-plugin-updater`) reads `https://download.langbot.app/desktop/updater.json`, then the same file on the latest GitHub release of `langbot-app/langbot-desktop` | Downloads the package for this OS and CPU (progress in bytes), verifies its signature against `plugins.updater.pubkey` in `tauri.conf.json`, stops LangBot, installs, and reopens the app, which starts LangBot again. |

Launcher update by platform:

- **Windows** (`windows-x86_64`): the package is the NSIS installer. It runs in passive mode (a progress window, no questions; the install is per-user, so no administrator prompt) and reopens the app. LangBot must be stopped first: the detached `lbctl _native-run` supervisor runs from the installed `lbctl.exe`, and Windows cannot overwrite a running executable. Once the installer starts, the app process exits; if the installer is cancelled or fails, reopen LangBot from the Start menu (the previous version is still installed).
- **macOS** (`darwin-aarch64`, `darwin-x86_64`): the package is `LangBot.app.tar.gz`; the updater swaps the bundle in place and the app reopens through `open`. When the user cannot write to the folder holding the app (a standard account and `/Applications`), macOS asks for an administrator password. An app started from the mounted disk image, or a still-quarantined app started from Downloads (Gatekeeper runs it from a read-only "AppTranslocation" copy), cannot replace itself: the app detects this and tells the user to move LangBot into Applications, with a link to the download page instead of "Update now". Files the updater writes carry no quarantine attribute, so the unsigned-app prompt does not come back after an update.
- An Intel build stays an Intel build (also under Rosetta), and the x64 Windows build updates to x64 on Arm PCs: the target is fixed at compile time.
- Update requests use the launcher's network settings (see System proxy below): a proxy from Environment variables first, then the system proxy when passing it is on, otherwise a direct connection. SOCKS-only proxies are not used for update requests.
- If the update fails before the installer runs (download, signature, stopping LangBot, the bundle swap), the current version keeps running, LangBot is started again if the update stopped it, and the panel offers "Retry" and the download page.

Builds made with `tauri dev` or without a bundle never offer an in-place launcher update.

### Signing and release artifacts

Update packages are signed with a Tauri updater key (minisign; unrelated to OS code signing). The public key is in `tauri.conf.json`; the private key and its password are the `TAURI_SIGNING_PRIVATE_KEY` / `TAURI_SIGNING_PRIVATE_KEY_PASSWORD` secrets of `langbot-app/langbot-desktop`. Losing the private key means installed apps can no longer update themselves and users must reinstall by hand, so keep a backup.

`tauri build` records the app version in each signature, and `plugins.updater.requireSignedVersion` makes the app reject a package whose signed version differs from the one the manifest announces. A tampered manifest therefore cannot pass an older signed release off as a new version.

`bundle.createUpdaterArtifacts` is off in `tauri.conf.json`, so local builds and this repository's CI need no key. The release workflow in `langbot-app/langbot-desktop` turns it on (`--config '{"bundle":{"createUpdaterArtifacts":true}}'`), which adds `LangBot.app.tar.gz` + `.sig` on macOS and a `.sig` for the NSIS installer on Windows, and publishes `updater.json` (version, per-platform URL and signature). The download mirror republishes it with mirror URLs.

## System proxy

Apps started from Finder / the Start menu get no `*_PROXY` variables, but uv (reqwest) on macOS and Windows still uses the OS proxy, while lbctl's Go mirror probe does not. Settings → System proxy → "Pass the system proxy to LangBot" (default on) reads the OS proxy (`scutil --proxy`, the Windows Internet Settings registry key) and passes it as `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` / `NO_PROXY` (loopback always bypassed) to every lbctl call, so lbctl's probe, uv and LangBot use the same path. Off: Desktop passes `LBCTL_SYSTEM_PROXY=off` (honored by lbctl v0.6.12+: direct probes, `NO_PROXY=*` for uv, no proxy variables for Core). Proxy variables set under Environment variables win. Code: `src-tauri/src/sysproxy.rs`.

## Migrating an existing instance

When other lbctl-managed instances exist (`lbctl list`, minus deleted ones and Desktop's own), the welcome card and Runtime settings offer "Migrate to Desktop". The dialog previews `lbctl migrate --from <dir> --to <desktop> --dry-run` (driver, versions, files/size, warnings) once Desktop is installed; otherwise Desktop installs first. The operation runs `lbctl migrate ... --yes --verbose` (lbctl ≥ v0.6.11): it stops both instances, backs up Desktop's data, copies, fixes the config, turns off the source's autostart (the source is kept), starts Desktop, and rolls back on failure.

## Usage telemetry

The launcher reports anonymous `desktop_event` records to `https://space.langbot.app/api/v1/telemetry` (contract: LANG-987): `app_launch`, `install`, `start`, `stop`, `restart`, `upgrade`, `app_update`, `configure`, `check_update`, `open_dashboard`, `open_browser`, `cloud_cta_click`, `quit`, each with outcome, duration and where it came from (panel / tray / startup / settings). Every record carries a random per-install id, app / Core / lbctl versions, OS, arch and locale. Failures add lbctl's failed step and error text with the home directory replaced by `~`; `configure` adds only the names of changed keys. No chat content, config values or paths.

Off switch: the "Send anonymous usage data" toggle in Runtime settings, or `LANGBOT_TELEMETRY=0`. `LANGBOT_DESKTOP_TELEMETRY_URL` points it elsewhere for testing. Code: `src-tauri/src/telemetry.rs`.

## Develop

Prerequisites: Node 22, Rust stable, and on Linux the Tauri system packages (`libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev`).

```bash
cd desktop
npm install
npm run fetch-lbctl          # downloads + verifies lbctl for the host target into src-tauri/binaries/
npx tauri dev
```

`node scripts/fetch-lbctl.mjs --target <triple> --version vX.Y.Z` fetches another target or lbctl release; the default version is pinned in the script.

## Build

CI: `.github/workflows/build-desktop.yaml` (manual dispatch, and on PRs touching `desktop/`) builds unsigned installers as workflow artifacts:

| Artifact | Contents |
| --- | --- |
| `langbot-desktop-macos-arm64` | `.dmg` for Apple silicon |
| `langbot-desktop-macos-x64` | `.dmg` for Intel Macs |
| `langbot-desktop-windows-x64` | NSIS `*-setup.exe` (per-user install, no admin) |

The workflow never creates a GitHub Release.

Local: `npx tauri build --target <triple>`.

## Unsigned beta: what users see

The beta is not code-signed (macOS bundles are ad-hoc signed only).

- macOS: the first open is blocked ("Apple cannot verify..."). Open **System Settings → Privacy & Security** and click **Open Anyway**, or run `xattr -dr com.apple.quarantine /Applications/LangBot.app`.
- Windows: SmartScreen shows "Windows protected your PC". Click **More info → Run anyway**.
- Windows: the first LangBot start may show a Windows Security prompt asking whether `python.exe` may use public networks. Local use works either way; allowing it is only needed to reach LangBot from other devices. On organization-managed PCs the Allow button can be disabled; just close the prompt.

## Known limits

- First install downloads about 300 MB (Python, uv, packages) and the first Core start initializes the database; expect 3–6 minutes. Later starts take seconds.
- About 500 MB of RAM while running.
- Box uses lbctl's native default, the host backend: agent commands run as the current user without a sandbox.
- macOS apps launched from Finder get a minimal `PATH`, so stdio MCP servers that need `node`/`npx` may not find them.
- Desktop can run next to an existing lbctl native instance (needs the bundled lbctl v0.6.10 or later). It picks its own HTTP and Plugin Runtime debug ports. If that instance already holds the Box port 5410, Desktop still runs, but stdio MCP servers inside Box are unavailable.
- Releases before v0.1.0-beta.3 have no updater: install a newer release by hand once.
