# n8n 工作流程 Agent

## 概覽

將 n8n 工作流程 Webhook 作為 LangBot 運行器執行。

## 套件資訊

- **運行器 ID**: `plugin:langbot-team/N8nAgent/default`
- **版本**: `0.1.2`
- **程式碼儲存庫**: [https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/n8n-agent](https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/n8n-agent)

## 主要能力

- **已啟用**: `streaming`, `tool calling`, `knowledge retrieval`
- **未宣告**: `multimodal input`, `interrupt`

## 設定

| 欄位 | 類型 | 必填 | 預設值 |
| --- | --- | --- | --- |
| `webhook-url` | `string` | 是 | 空 |
| `auth-type` | `select` | 是 | `none` |
| `basic-username` | `string` | 否 | 空 |
| `basic-password` | `secret` | 否 | 空 |
| `jwt-secret` | `secret` | 否 | 空 |
| `jwt-algorithm` | `string` | 否 | `HS256` |
| `header-name` | `string` | 否 | 空 |
| `header-value` | `secret` | 否 | 空 |
| `advanced-settings` | `boolean` | 否 | false |
| `timeout` | `integer` | 否 | `120` |
| `output-key` | `string` | 否 | `response` |
| `response-handling` (`reply` / `ignore`) | `select` | 否 | `reply` |
| `basic-encoding` (`utf-8` / `latin1`) | `select` | 否 | `utf-8` |
| `langbot-assets-enabled` | `boolean` | 否 | false |
| `langbot-assets-gateway-host` | `string` | 否 | `0.0.0.0` |
| `langbot-assets-gateway-port` | `integer` | 否 | `8765` |
| `langbot-assets-gateway-request-timeout` | `integer` | 否 | `60` |
| `langbot-assets-token-ttl` | `integer` | 否 | `3600` |
| `langbot-assets-input-name` | `string` | 否 | `langbot_asset_run_token` |

## Host 權限

- **`tools`**: `detail`, `call`
- **`knowledge_bases`**: `retrieve`
- **`history`**: `page`
- **`storage`**: `plugin`

## 安裝與使用

1. 從 LangBot 外掛市場安裝此外掛。
2. 在 Pipeline 的運行器選擇器中選取下方運行器 ID。
3. 依照設定表填入連線資訊；密鑰欄位請使用管理介面保存。

## 安全與限制

- 運行器只能使用本次執行授權的 LangBot 資源。
- 外部服務的可用性、模型能力與速率限制由對應平台決定。
- 完整行為、進階設定與產品特定限制請參閱根目錄中文 README 或英文 README_en_US.md。

### Provider identity compatibility (`user-id-source`)

Per-pipeline Runner parameter, not plugin-global configuration. `sender` remains the default.
A `sender` run whose Host actor is missing or empty is refused before any upstream request, instead of minting a per-run provider user; select `legacy-session` explicitly when a conversation-scoped provider user is intended.
Explicit `legacy-session` preserves native provider identity using trusted Host run context only;
missing identity fails before any upstream request, never falls back to the sender or business params.
`legacy-session` uses `conversation.launcher_type` (`group`/`person`) plus `_` plus the exact `conversation.launcher_id`. Host must project the native Query.session launcher into those fields, including interaction/resume runs. Upgrade older Hosts that omit these fields for chat messages.

排程對話沒有 launcher 時，`legacy-session` 使用 Host 提供的 `delivery.reply_target` 識別群組或私人對話。一般訊息與互動恢復仍需 Host 提供 launcher。

Provider conversation/session persistence remains Runner-owned. Configuration migration does not import old conversation IDs, threads, transcripts, pending forms or files; finish/cancel pending work or perform a separately authorized state migration. Changing identity on an existing stored provider conversation requires an explicit reset/migration decision.
