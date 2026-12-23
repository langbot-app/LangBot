# DeerFlow Agent

> **Community maintained.** This plugin is not maintained by the LangBot team. It stays in the repository for existing users and is maintained by the community. The official team does not fix bugs in, test, or guarantee compatibility for it, and automated tests and certification do not cover it. Community pull requests are welcome.
>
> **社区维护。** 本插件不由 LangBot 官方维护，保留在仓库中供现有用户继续使用，由社区维护。官方不负责修复问题、不做测试，也不保证兼容性，自动化测试和认证不覆盖本插件。欢迎社区提交 PR。

Credentials and provider identifiers are opaque: `api-key`, `auth-header`, `assistant-id`, and `model-name` keep explicit whitespace and empty values. A nonempty `auth-header` overrides Bearer `api-key`. Invalid string/boolean/integer types fail with a field-only configuration error rather than being substituted.

## Files in a conversation

LangBot uploads this message’s approved original attachments to the DeerFlow thread and gives the agent the virtual paths returned by the upload API. To return a file, the agent must call `present_files` on a file under `/mnt/user-data/outputs/`. The Runner reads successful tool updates from this run. Existing thread artifacts, files mentioned in text and failed tool calls do not select a file.

File return is enabled by default when the Host grants it for the run. Set `output-files-enabled` to false to turn off file return independently of input attachments. File transfer requires an SDK and service version supporting the APIs above.

## Overview

Run a DeerFlow LangGraph agent as a LangBot Runner.

## Package information

- **Runner ID**: `plugin:langbot-team/DeerFlowAgent/default`
- **Version**: `0.1.2`
- **Repository**: [https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/deerflow-agent](https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/deerflow-agent)

## Capabilities

- **Enabled**: `streaming`, `multimodal input`
- **Not declared**: `tool calling`, `knowledge retrieval`, `interrupt`

## Configuration

| Field | Type | Required | Default |
| --- | --- | --- | --- |
| `api-base` | `string` | Yes | `http://127.0.0.1:2026` |
| `api-key` | `secret` | No | Empty |
| `auth-header` | `secret` | No | Empty |
| `assistant-id` | `string` | Yes | `lead_agent` |
| `advanced-settings` | `boolean` | No | false |
| `model-name` | `string` | No | Empty |
| `thinking-enabled` | `boolean` | No | false |
| `plan-mode` | `boolean` | No | false |
| `subagent-enabled` | `boolean` | No | false |
| `max-concurrent-subagents` | `integer` | No | `3` |
| `timeout` | `integer` | No | `300` |
| `recursion-limit` | `integer` | No | `1000` |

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
