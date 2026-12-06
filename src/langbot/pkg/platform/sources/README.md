# Legacy adapters (frozen)

The single-file adapters in this directory are **legacy and no longer updated**.

- Do not modify, fix or extend anything here, and do not add new adapters to this directory.
- New platform adapters and all adapter work go into `src/langbot/pkg/platform/adapters/<platform>/` (event-based adapter layout: `adapter.py`, `event_converter.py`, `message_converter.py`, `api_impl.py`, `platform_api.py`, `types.py`, `errors.py`, `manifest.yaml`). If a platform only exists here, port it to `adapters/` instead of patching it.
- References: `dev-docs/event-based-agents/03-adapter-structure.md`, `01-event-system.md`, `02-platform-api.md`, and `dev-docs/event-based-agents/adapters/acceptance-checklist.md`.

## Community-maintained adapters

The following adapters are **not maintained by the LangBot team**. They stay in the repository for existing users, are maintained by the community, and are marked "Community maintained" on the adapter selection page (`spec.community_maintained: true` in their manifests):

- Satori (`satori.py`)
- Matrix (`matrix.py`)
- Mattermost (`mattermost.py`)
- KOOK (`kook.py`, plus `../adapters/kook/`)
- Everything under `legacy/` (GeWeChat, Nakuru, qq-botpy)

The official team does not fix bugs in, test, or guarantee compatibility for these adapters. Automated tests do not cover them. Community pull requests are welcome.

## 社区维护的适配器

以下适配器**不由 LangBot 官方维护**。它们保留在仓库中供现有用户继续使用，由社区维护；在适配器选择页上会标注「社区维护」（manifest 中的 `spec.community_maintained: true`）：

- Satori（`satori.py`）
- Matrix（`matrix.py`）
- Mattermost（`mattermost.py`）
- KOOK（`kook.py` 以及 `../adapters/kook/`）
- `legacy/` 目录下的全部适配器（GeWeChat、Nakuru、qq-botpy）

官方不负责修复问题、不做测试，也不保证兼容性，自动化测试不覆盖这些适配器。欢迎社区提交 PR。
