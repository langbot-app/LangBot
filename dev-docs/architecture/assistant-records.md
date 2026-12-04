# Workspace assistant turn records

Each turn of a workspace-assistant conversation (one `AssistantService.turn` call: a message, an approval, a setup choice or a continuation) leaves one row in `assistant_turns`, so conversations can be reviewed and the assistant improved. Records never leave the instance by themselves: self-hosted LangBot has no upload path; LangBot Cloud may use them to improve the assistant (stated in the settings UI).

## What a row holds

| Column | Meaning |
| --- | --- |
| `conversation_uuid`, `account_uuid`, `revision`, `kind` | Which conversation and member, the conversation revision the turn ran at, what started it (`message` / `approval` / `choice` / `continue`). |
| `started_at`, `ended_at`, `status`, `error` | Wall time and the conversation status/error code the turn ended in. |
| `model_uuid`, `model_name`, `input_tokens`, `output_tokens` | The model and summed token usage. |
| `prompt_version`, `tools_version` | 12-hex fingerprints of the system prompt (incl. sandbox note) and tool list the model saw last; group records by them after prompt or tool changes. |
| `steps` | Model calls (`model`, `status`, `error`, `ms`, `first_event_ms`, `attempts`, tokens) then tool calls (`name`, `operation_id`, `status` ok/error/denied, `ms`; `ms` is null for calls rejected before execution). |
| `messages` | The messages the turn added, with **untruncated** tool results (secret-redacted, up to 512 000 chars); the conversation itself keeps a 16 000-char preview. |
| `feedback`, `feedback_note`, `feedback_at` | The member's 👍/👎 and optional note on the turn. |

Messages carry a `turn` key in `assistant_conversations.messages` so the WebUI can attach feedback; `assistant_context._for_model` strips it before anything reaches a provider. Token usage comes from `request_policy.llm_call_observer`, a context variable the requester reports every call to (the assistant invokes models without a pipeline query, so monitoring never saw these calls). A record that cannot be written is logged and never fails the turn.

## Retention, export, feedback

- Workspace metadata `assistant_record_retention_days` (0 = keep until deleted, the default and the behaviour before this table; 1–3650). The shared maintenance loop deletes turns and non-running conversations older than that every hour. Shortening retention is confirmed in the UI because it deletes every member's history.
- Operations (`assistant_operations.py`, account principals, exposure `none`): `assistant.records.settings.get` (resource.view), `assistant.records.settings.update` (workspace.update, risk dangerous), `assistant.records.export` (workspace.update; paged, oldest first, `next` cursor). HTTP: `GET/PUT /api/v1/assistant/records/settings`, `GET /api/v1/assistant/records/export?since=&until=` streams JSON Lines.
- Feedback stays on the conversation routes: `POST /api/v1/assistant/conversations/<id>/feedback {turn, rating: up|down|null, note}`; only the conversation's owner can rate. `GET /api/v1/assistant/conversations/<id>` returns `feedback: {turn: {rating, note}}`.
- Export includes every member's conversations of the Workspace; admins see this in the UI. Identity in the export is `account_uuid` only.
