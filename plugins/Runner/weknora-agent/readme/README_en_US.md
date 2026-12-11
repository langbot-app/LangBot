# WeKnora Agent

> **Community maintained.** This plugin is not maintained by the LangBot team. It stays in the repository for existing users and is maintained by the community. The official team does not fix bugs in, test, or guarantee compatibility for it, and automated tests and certification do not cover it. Community pull requests are welcome.
>
> **社区维护。** 本插件不由 LangBot 官方维护，保留在仓库中供现有用户继续使用，由社区维护。官方不负责修复问题、不做测试，也不保证兼容性，自动化测试和认证不覆盖本插件。欢迎社区提交 PR。

`agent-id` is optional in both modes. When omitted, `chat` uses `builtin-quick-answer` and `agent` uses `builtin-smart-reasoning`; an explicit empty value omits the provider ID. Explicit saved IDs are never replaced. `knowledge-base-ids` are remote WeKnora IDs in both modes, not LangBot knowledge base UUIDs.

## Files in a conversation

Both Agent and knowledge chat pass authorized originals in the current request. Supported images use WeKnora’s inline image field and documents use its inline document field (up to five documents). In Agent mode, generated files arrive after the assistant completes. LangBot downloads them by session, assistant message and artifact index. Knowledge references and links in the answer remain part of the normal response.

File return is enabled by default when the Host grants it for the run. Set `output-files-enabled` to false to turn off file return independently of input attachments. File transfer requires an SDK and service version supporting the APIs above.

## Overview

Run a WeKnora agent or knowledge-base chat app as a LangBot Runner.

## Package information

- **Runner ID**: `plugin:langbot-team/WeKnoraAgent/default`
- **Version**: `0.1.2`
- **Repository**: [https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/weknora-agent](https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/weknora-agent)

## Capabilities

- **Enabled**: `streaming`
- **Not declared**: `tool calling`, `knowledge retrieval`, `multimodal input`, `interrupt`

## Configuration

| Field | Type | Required | Default |
| --- | --- | --- | --- |
| `base-url` | `string` | Yes | `http://localhost:8080/api/v1` |
| `api-key` | `secret` | Yes | Empty |
| `app-type` | `select` | Yes | `agent` |
| `agent-id` | `string` | No | `chat`: `builtin-quick-answer`; `agent`: `builtin-smart-reasoning` |
| `knowledge-base-ids` | `array[string]` | No | `[]` |
| `web-search-enabled` | `boolean` | No | false |
| `advanced-settings` | `boolean` | No | false |
| `timeout` | `integer` | No | `120` |
| `base-prompt` | `string` | No | `请回答用户的问题。` |

## Host permissions

- **`storage`**: `plugin`

## Installation and usage

1. Install the plugin from the LangBot plugin marketplace.
2. Select the Runner ID below in the Pipeline Runner selector.
3. Fill in connection settings from the table and store credentials in secret fields in the admin UI.

## Security and limitations

- The runner can use only LangBot resources authorized for the current run.
- Availability, model abilities, and rate limits depend on the external service.
- See the full Chinese README at the package root for advanced behavior and product-specific limitations.


## SDK 0.6.1 shared-runtime candidate

See [shared-runtime boundaries and upgrade notes](SHARED_RUNTIME.md) before upgrading.
