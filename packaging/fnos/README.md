# LangBot for fnOS

This directory owns the native fnOS build. The only integration outside it is the [dedicated workflow](../../.github/workflows/build-fnos-fpk.yaml). Core, the in-tree SDK and the frontend are read from Git `HEAD`. Commit changes to those inputs before packaging. The fnOS templates and hooks come from this directory in the working tree.

## Build unsigned test packages

Use Linux x86_64 or aarch64, Git, Python 3.12 with Pillow, Node.js 22 with npm, and network access. Windows fnpack can drop executable bits, so use the Linux workflow from Windows. Run from the repository root.

```bash
bash packaging/fnos/build.sh
bash packaging/fnos/build.sh --platform arm
FPK_VERSION=v4.12.2-5 bash packaging/fnos/build.sh --platform x86
```

The default builds both architectures. The builder exports selected committed paths into a temporary directory, uses the frontend's declared pnpm version with its frozen lockfile, and copies only the built WebUI into the runtime tree. It downloads [fnpack 1.3.4](https://developer.fnnas.com/docs/cli/fnpack/) with pinned SHA-256 and extracts one Linux uv executable from the matching hash-checked wheel in the Core lockfile. It checks the in-tree SDK, then runs `fnpack build --nosign` and verifies both archive layers before copying results to `packaging/fnos/dist/`.

- `langbot-<version>-fnos-x86.fpk` targets x86_64.
- `langbot-<version>-fnos-arm.fpk` targets aarch64.
- Each package has a `.sha256` companion. Verify from the output directory with `sha256sum -c *.fpk.sha256`.

The default version comes from Core project metadata. An explicit `FPK_VERSION` takes precedence. The builder strips a leading `v` and a trailing `-fnos`. For a bare `X.Y.Z`, it appends the packaging revision listed in `FPK_REVISIONS` when present. Core `4.12.2` and tag `v4.12.2` both produce `4.12.2-5`. An explicit `X.Y.Z-R` keeps its revision. The version label does not select a source checkout.

Development versions such as `4.12.3.dev0` map to `4.12.3-0` inside the manifest. Keep development builds on test devices. The filename preserves the development label. Other prerelease suffixes are unsupported by this builder.

Manual Actions runs and packaging pull requests produce test artifacts. Published non-prerelease Core releases with `v` tags attach both unsigned packages and their checksums through a separate write-enabled job. No job imports certificates. Keep all private keys, CSRs, developer certificates and signed packages outside the checkout and every synchronized folder. The [developer center](https://developer.fnnas.com/docs/quick-started/app-signing/) requires a separately signed build for store submission. Never submit the unsigned artifacts there.

## Local offline build for the store

Run `python3 -m pip install packaging` and `bash packaging/fnos/build.sh --bundle-deps` on the release checkout. This adds `-offline` to the unsigned filenames. Keep signing separate and local. The build selects Linux CPython 3.12 distributions for each architecture from the frozen export, verifies the locked hashes and includes the pinned build tools from `build-tools.txt`. Recheck those pins when the build backends change. Test with an empty data share and no network on both architectures before signing.

## Installation and upgrades

After port selection, the installation wizard asks users to acknowledge that initial setup may take 5–10 minutes. Upgrades skip this step.

When Core telemetry is enabled, the existing instance heartbeat reports `deploy_source` as `fnos_x86_64` or `fnos_arm64` and uses the fnOS package version (`TRIM_APPVER`) for `deploy_tool_version`. Core omits an absent version. The launcher adds no network requests and leaves `space.disable_telemetry` unchanged.

The LangBot icon opens the WebUI in a browser tab or external Web view using the selected HTTP port. Both [fnOS entry definitions](https://developer.fnnas.com/docs/core-concepts/app-entry/) use `type=url`.

The launcher sets `LANGBOT_PLUGIN_FILE_STORAGE_DIR` to `temp/lbp` under the resolved share path before starting Core. The SDK rejects symbolic links in transfer paths, including the compatibility `data/` link. If the WebUI opens but plugins are unavailable, check the application log for `Connected to instance-scoped plugin runtime` and `Connected to Box runtime via stdio`. On the NAS, the default plugin health endpoint is `http://127.0.0.1:5401/healthz`.

Installed plugins have separate `plugin-runtime/installations/<id>/rpc-transfer` directories. The fnOS build resolves the `data/` alias in the staged SDK's `PluginArtifactStore` constructor call. This keeps the runtime and worker on the same physical path without passing the fnOS environment to plugins. Review this packaging adjustment when the SDK changes.

The [wizard port in the manifest](https://developer.fnnas.com/docs/core-concepts/manifest/) requires fnOS 1.2.1200 or later. The default is 5300. Re-enter the existing port during an upgrade to keep it. The upgrade wizard leaves it blank to avoid silently resetting a custom port. Custom webhook domains are preserved.

The package uses the dedicated `langbot` application user and declares `nodejs_v22` and `python312`. Install these fnOS prerequisites first. Online packages try Tsinghua, Alibaba Cloud and then PyPI during installation and upgrade. Offline packages use only the bundled wheelhouse for Python dependencies including SeekDB, Milvus and Valkey. Plugins and external services may still need network access. Check `logs/install-debug.log` or `logs/upgrade-debug.log` in the data share on failure.

**Legacy installations** using `ai.langbot` have a separate application ID and share. Back up the old data while the service is stopped. Keep the original backup, install `langbot` separately, stop it and migrate the application data to `langbot/data` with permissions for the new package user. Keep the newly installed virtual environment and caches. Verify configuration, database, plugins and knowledge bases before retiring the old instance. There is no automatic cross-ID migration. If a legacy `target/langbot/data` directory differs from the persistent data share, the lifecycle scripts stop for manual recovery.

## Verification

Install PyYAML and packaging alongside Pillow for the tests.

```bash
python3 -B -m unittest discover -s packaging/fnos -v
for script in packaging/fnos/build.sh packaging/fnos/app/setup.sh packaging/fnos/cmd/*; do bash -n "$script" || exit 1; done
```

Before release, test each architecture on fnOS with a clean install, a non-default port, a conflicting port, restart, same-ID upgrade and uninstall with data retention. Verify the UI opens, existing data remains readable, and the plugin runtime stops with the app. Check the legacy migration separately on a copy of the old data.
