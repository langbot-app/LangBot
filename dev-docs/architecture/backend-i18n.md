# Backend message language

Workspace settings expose one **Workspace language**, independent of each member's
WebUI language. It selects LangBot-owned API business errors, model error prefixes,
Pipeline default notices and international platform replies. Supported locales are
`en_US`, `zh_Hans`, `zh_Hant`, `ja_JP`, `es_ES`, `ru_RU`, `th_TH`, `vi_VN`, `pt_BR` and `ko_KR`.
Workspaces without a setting default to English. Existing custom messages and
historical records are not rewritten.

## Initial language and time zone

Password setup and Space OAuth on a singleton use the first owner's
`X-LangBot-Language` and optional IANA `timezone` from the registration or
callback body. Only a successful initial owner binding triggers the write.

In multi-Workspace Cloud the directory projection reports newly active rows
after commit, including transitions from provisioning. The membership table
allows one active owner. A detached task reads that owner's
language through the signed owner-languages API. English applies until the
lookup succeeds and remains the fallback if Space is unavailable.

Space has no account time zone. New Cloud Workspaces store `initial_timezone_owner`
in tenant metadata until that owner supplies a valid browser zone through an
authorized OAuth callback or direct launch. A support session cannot set it.
The time zone defaults to UTC. Each setting uses insert-on-conflict-do-nothing,
so a late response cannot replace a manual choice. Replayed projections and
existing Workspaces without settings do not trigger initialization.

## Storage and boundaries

`pkg/i18n/workspace.py` stores `message_language` in existing `WorkspaceMetadata`;
no database migration or instance-wide configuration is needed. Reads and writes
use tenant-scoped units of work. GET/PUT `/api/v1/workspaces/current/language`
require `workspace.view` / `workspace.update`; matching MCP tools are
`get_workspace_message_language` and `set_workspace_message_language`.

An authenticated Workspace takes precedence over the browser's
`X-LangBot-Language` header. The header supplies presentation language only for
account-only or unauthenticated responses and never selects a tenant. HTTP, MCP,
Pipeline and adapter boundaries set a ContextVar so concurrent Workspaces do not
share a language. Adapter SDK thread callbacks use their owning bot's cached
Workspace language, never the calling request's language.

The per-application cache holds at most 256 Workspaces for 30 seconds. Local
writes update the cache immediately; other processes refresh at the next async
message/request boundary after expiry. A running operation keeps its selected
language. Synchronous SDK callbacks use the most recently loaded value.

## Pipeline overrides

The output `misc` section accepts these optional string settings:

| Setting | Default purpose | Placeholder |
| --- | --- | --- |
| `failure-hint` | Request/runner execution failure | none |
| `rate-limit-hint` | Rate limit reached | none |
| `content-filter-hint` | Message rejected by content filter | none |
| `content-filter-error-hint` | Content check failed | none |
| `tool-call-hint` | Tool call notification | `{tools}` |
| `knowledge-retrieval-hint` | Knowledge retrieval activity notification | `{name}` |
| `runner-not-found-hint` | Configured runner missing | `{runner}` |
| `runner-not-authorized-hint` | Runner authorization failure | none |
| `runner-unavailable-hint` | Runner temporarily unavailable | none |

Blank values inherit the Workspace translation. Custom text is emitted literally
with only the documented placeholder replaced. The previous shipped
`failure-hint` value `Request failed.` also inherits language; this avoids a data
migration. Existing output switches (including tool-call visibility and exception
handling) retain their behavior.

## Adding messages

Pipeline output `misc.activity-enabled` enables sequential Host activity notices.
`activity-show-source` optionally includes the translated origin category and known
source name. `activity-knowledge` and `activity-tool` default to true and independently
control notices without changing execution. Tool calls and nested knowledge retrieval
emit separate notices without plugin-specific suppression. Defaults use 🛠️ for tools
and 🔍 for retrieval; custom text stays literal. Each real
operation emits a separate notice, including repeated names. A query-owned lock
serializes delivery; awaited sends have a bounded timeout and cancellation propagates.
Delivery uses the resolved bot policy for mentions and quotes and rechecks the Workspace execution binding immediately before sending. WeCom uses a non-final progress update; terminal pipeline interruptions explicitly close the stream. Notices never enter model history or final answer chunks. When enabled this replaces
legacy `track-function-calls` output. An explicit false disables notices; legacy
behavior remains only for configurations without the new master switch.

Activity notices are Chat-only and use `output.misc`. Orchestration disables them
for standalone Agent bindings. Legacy Agent `config.activity` and workflow
graph/node activity settings are ignored. Workflow progress uses explicit reply
steps; debug and event execution records remain available. Feishu/Lark streaming
notices reuse the reply card; final answer content replaces progress text.

Use `pkg.i18n.t()` with a stable English template and named parameters. Add the
same key and placeholders to all ten JSON catalogs. The catalog parity test
checks completeness and formatting. `pipeline_notice()` handles configurable
notices. Exact aliases at the API response boundary cover legacy business wording;
do not add substring replacement of arbitrary error text.

China-only adapters, field validation diagnostics, raw provider/plugin errors,
tracebacks, protocol values and machine-readable status codes are outside this
translation layer. Their values remain useful for diagnostics and interoperability.
Model errors translate LangBot's category/prefix while retaining upstream detail.
Plugin-authored content must use the plugin's own localization. System prompts and
user-authored content are not translated.

Locale JSON files are included in Python package data. Focused coverage lives in
`tests/unit_tests/test_backend_i18n.py`, the Workspace HTTP integration tests and
`web/tests/e2e/workspace-language.spec.ts`.
