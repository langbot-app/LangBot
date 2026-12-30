# Retiring langbot-team/AgenticRAG 0.1.8

## Release order and recovery window

The minimum Cloud and self-hosted deployment is **the Core build containing #4180** (development baseline 4.12.4), SDK/Runtime 0.7.38 and LocalAgent 0.2.24. A stock 4.12.4 version string alone does not identify the cutover build. Confirm the migration module and both Runner selectors are present. The first released Core tag containing the patch must be recorded in the release notice. LangRAG 0.3.0 is the tested engine. Keep the current indexes.

1. Make the new Runner and migration command available first. Retain the previous Core, SDK, Runner, signed offline package and installation storage privately for rollback. Keep existing workspaces on their working combination until preflight is complete. Never roll out the removal-only Core to an active legacy workspace.
2. Freeze configuration changes. For each affected Chat and independent Agent, send a controlled request on the **old** installation after the last configuration change. Inspect the run's final tool source, call grant, selected bases and prompt. Check every bot, route override and direct Chat entry. Include a question with no search and one with a known hit. Compare the model requests with LangRAG observability. Keep the probe receipts. Review custom scripts, imported packages and remote Runner configuration separately.
3. Close ingress including schedules and workflow triggers. Drain all runs on the old combination before changing either package. Back up the database and plugin storage together. Install LocalAgent 0.2.24 using the existing installation flow, confirm its permissions and discovery, and keep ingress closed. Stop Core and Runtime writers. Mixing the new Runner with a still-active old listener during live traffic can expose two tools.
4. Run the command from the candidate checkout using the environment containing the candidate Core. Set `LANGBOT_MIGRATION_URL` through the deployment secret manager to the existing absolute SQLite URL (`sqlite+aiosqlite:////path/to/langbot.db`) or PostgreSQL asyncpg URL. Cloud operators use the owning deployment's maintenance role and repeat per workspace. Never supply a production URL to pytest.

```sh
python -m langbot.pkg.persistence.retire_agentic_rag "$WORKSPACE_UUID" preview
python -m langbot.pkg.persistence.retire_agentic_rag "$WORKSPACE_UUID" apply
python -m langbot.pkg.persistence.retire_agentic_rag "$WORKSPACE_UUID" preview
```

5. Resolve every `manual` path before applying. Exit 2 means blocked. An absent or inactive installation requires no cutover. The command recalculates eligibility on apply. It reads selected IDs, current grants, the latest completed processor authorization since the last processor/legacy installation change and bot hook policies. Tool authorization belongs to the processor. Bot policies affect listener delivery. A probe cannot attest external scripts, custom listeners or subsequent package changes. If any inputs drift, repeat preflight. No probe, ambiguous source, conflicts and unresolved references require review. Do not fabricate a run or change grants to clear a block.
6. The workspace transaction records original and replacement processor configurations and the installation identity, digest and revision in `workspace_metadata`. It advances configuration revisions and disables the original installation in place. Original plugin configuration, grants, documents and index generations remain in their existing rows. Restart the matching Runtime and Core, confirm the old installation stays disabled and test the same conversation. Verify one native tool and one knowledge instruction, no automatic search in on-demand mode, correct source IDs and a persisted final answer. Resume ingress only after verification. Repeating apply is safe after a lost response.
7. Keep rollback assets until every workspace has passed the checks and its owner accepts the cutover. Before deleting the retained installation, stop ingress, drain and stop writers for any rollback. Run `python -m langbot.pkg.persistence.retire_agentic_rag "$WORKSPACE_UUID" rollback`, restore the original Runner package and previous Core/Runtime combination, then restart and verify the original tool. Configuration or installation drift blocks blind restoration. Reconcile later edits with the backup before retrying. A database transaction interrupted before commit leaves the original configuration intact.

## Manual decisions

- **Conflicting Chat routes**. Keep the original Chat for direct/debug use. Clone the Chat for routes with different requirements, copy only their existing selections and grants, rebind each affected route, and review session continuity. If the direct entry of a clone cannot match its route, leave the workspace on the old combination until the owner resolves the difference. A disabled route matters when re-enabled.
- **External Runner or custom workflow**. Verify native list, search and read support on that Runner. Use its documented equivalent or explicitly move to LocalAgent with the same selected bases and permissions. Review saved workflow versions before restoring them. Custom prompts are reported by location and never rewritten. Review immutable references as a migration blocker. Search external scripts and old exports for `query_knowledge` and the official package ID. Check the owner before editing a similarly named third-party tool.
- **Tool calls**. Replace `query_knowledge({"action":"list"})` with `knowledge({"action":"list"})`. Replace `query_knowledge({"action":"query","query_text":"returns","kb_ids":["a","b"]})` with `knowledge({"action":"search","query_text":"returns","kb_ids":["a","b"]})`. Use `results[].kb_id`, `chunk_id`, `document_id`, `text` and `failed_kb_ids`. Never expand a failed subset to all bases. Read with `knowledge({"action":"read","kb_id":"a","chunk_id":"c","window":1})` or pass `document_id`, `offset` and `limit`. Follow `next_offset` or use the chunk ID with `window: 0` and `text_offset` set to `next_text_offset`. Unsupported reads return an error. Use search within the original scope.
- **Old packages**. Quarantine old archives outside automatic installation paths. Inspect imports in staging before enabling them. The generic offline installer is still available. Remove the obsolete selection from deployment manifests and disable private mirrors or jobs that republish it. Never restore an old DB export over a live workspace.

## Release operator sign-off

Source removal and Marketplace removal have separate receipts. After migration acceptance, stop new installs, recommendations, updates, scheduled builds and publication for the exact official ID. Delist it in the Marketplace and read back search, detail, install-by-ID, recommendations and nightly results. Check both Cloud and a fresh self-hosted installation. Verify LangRAG and third-party tools remain discoverable. Record the time, deployed versions and receipts. Catalog tests alone cannot establish live Marketplace state.

## Candidate verification on Linux

Uncommitted patch over `9e4cebb63a4`. The previous stack used checkout `6d88ee253ff`, in-tree SDK 0.7.38, LocalAgent 0.2.23, AgenticRAG 0.1.8 and LangRAG 0.3.0. The candidate uses the same SDK and engine, LocalAgent 0.2.24 and the patched Core. The HTTP model is scripted. No remote model, Marketplace or customer installation is involved.

### #4180 acceptance matrix

| Priority and boundary | Observations on isolated fixtures | Detecting tests and remaining limits |
| --- | --- | --- |
| P0 · fresh and populated databases | Fresh SQLite and PostgreSQL 16 Core installations, then separate upgrades from populated installations. Both retain the same Chat, route policy, installation IDs, grants, library, file and text chunks. Duplicate apply and rollback are idempotent. | `test_agentic_rag_upgrade.py` exercises the HTTP and Runtime path. `test_retire_agentic_rag.py` uses two workspaces, interrupts the transaction, reopens and checks index state and restoration conflicts. Restricted Cloud roles remain unverified. |
| P0 · original installation | Installed LocalAgent 0.2.23, LangRAG 0.3.0 and AgenticRAG 0.1.8 through the local package API. Preview blocked on the old Runner. Updated to 0.2.24, applied twice and restarted. Restored the original stack and completed another query. | `test_agentic_rag_upgrade.py` builds ZIPs from the trusted legacy checkout and compares the installed manifest versions. It does not download historical Marketplace assets. |
| P0 · four lookup modes | Automatic = 1 search, mixed = 2, on demand without a search = 0, one explicit search = 1, both off = 0. | `test_knowledge_customer_journey.py` diffs LangRAG telemetry and checks actual provider requests, including a model without the legacy function flag. |
| P0 · results | The full-text journey checks an empty search, a revised hit, source IDs, a full document read and exactly two out of three selected libraries with separate markers. | `test_knowledge_tool.py` covers partial failure, denied subsets and long reads. `test_rag_document_identity.py` checks scoped passage order and visibility. `test_knowledge_images.py` checks native search and page payloads on both SQL backends. MinIO was not exercised. |
| P0 · isolation | A mixed-policy shared Chat blocks the entire workspace transaction. Out-of-workspace, empty and revoked selections cannot gain a grant. A separately installed third-party tool with the old name returns its own marker alongside native lookup. | `test_retire_agentic_rag.py`, `test_agentic_rag_compatibility.py`, `test_resource_builder.py`. Shared-route conflicts were verified with real SQL rows. They still require operator resolution. |
| P0 · conversations | Chat and Agent streaming requests, non-streaming scheduled Chat, fallback after a scripted primary 401, restart, prior reply and completed history. Rollback while a real request is paused returns blocked and preserves its frozen authorization. | `test_knowledge_customer_journey.py`, `test_agentic_rag_upgrade.py`, `test_sdk_runtime.py`. The latter also checks non-streaming fallback over SDK WebSockets. |
| P1 · compatibility | Full-text, vector, hybrid, LongTermMemory, WeKnora connector, Dify Runner, custom prompt location, old archive, timeout and unsupported read paths were exercised. | `test_rag_quality.py`, `test_rag_document_identity.py`, plugin suites and `test_external_runner_protocol[dify]`. External providers were simulated. Deployed third-party workflows and arbitrary user scripts still require inventory. |
| P1 · distribution | The catalog omits the retired path and the packaging selector rejects it. The LocalAgent 0.2.24 package built locally. Fresh installations use only LocalAgent and LangRAG. | `plugins/scripts/test_repository.py` and the new installation journey. Search, details, install-by-ID, recommendations, external nightly publication and actual delisting need release-operator receipts. |

The five rows below belong to a single conversation in each upgrade test. The scripts assert the final text, the tool schema, historical continuity, engine call counts and the final installation state. The fourth turn pauses the provider before it responds. The attempted rollback must leave both the live authorization and installation state unchanged.

| Turn | Stack | Tool receipt | Reply | New retrievals |
| --- | --- | --- | --- | ---: |
| 1 | Legacy | `query_knowledge` | OLD_OK | 1 |
| 2 | Candidate after restart | `knowledge` | NEW_OK | 1 |
| 3 | Candidate after primary failure | `knowledge` | NEW_OK | 1 |
| 4 | Candidate during blocked rollback | none | NO_SEARCH | 0 |
| 5 | Legacy after rollback and restart | `query_knowledge` | ROLLBACK_OK | 1 |

The PostgreSQL 16.16 and SQLite upgrade journeys both passed. The final required Daily run passed all 27 cases with zero skips. The two-backend SQL matrix passed 118 cases. The third-party fixture declares no capabilities and only a Tool component. It returned its own marker, and the native search still returned the selected document.

### Strict log scan

All four raw console streams of each normal knowledge journey were scanned with the repository allowlist and `--strict`. SQLite, PostgreSQL and the third-party tool journey each had zero unparsed lines and zero blocking groups. The allowlist and the 5% threshold were unchanged. The original SQLite capture had the following six groups.

| Original group | Count | Diagnosis and action |
| --- | ---: | --- |
| LiteLLM `get_model_cost_map` | 1 | The remote pricing URL reset the connection. Use the packaged map in the test process. |
| LiteLLM `_next_retry_wait` | 2 | The same failed fetch scheduled two retries. The local map removes that network dependency. |
| LiteLLM `_retry_remote_fetch_in_background` | 1 | The third failed attempt retained local prices. The fixture now starts with local prices. |
| Native tool initialization | 1 | Box was explicitly off. Log this configuration at INFO, retaining the warning when a backend is expected and unavailable. |
| Unparsed standard error | 4 | LiteLLM also wrote those four diagnostics directly to stderr. Parse their level, source and line. Replaying the original output still fails strict mode with the warnings visible. |
| Unparsed standard output | 17 | Ten lines of the exact startup banner, one configuration migration, four environment override names, the instance ID and edition. Recognize the full banner at the beginning and anchored startup formats. Unknown lines and incomplete banners remain unparsed. |

The upgrade is a separate negative test. Scan its three phases independently. Unmodified legacy binaries still warn about disabled Box. Injecting a 401 produces three warning groups from Core, Runtime and LocalAgent. The four-line LiteLLM help block is recognized as informational only when complete. Both old phases retain one Box warning group each. The raw strict scans for these three phases fail by design while the functional assertions pass. Preserve these findings separately from clean-install scan results. No production warnings or failure receipts are suppressed.

### Reproduction

Use a trusted checkout at the old revision for `LANGBOT_LEGACY_ROOT`. Use a **different empty disposable database for each HTTP test**. The SQL-only matrix uses `TEST_POSTGRES_URL` with schema creation rights. Leave `LANGBOT_REGRESSION_DATABASE_URL` unset for SQLite. Keep test reports and logs private.

```sh
export LANGBOT_KEEP_RUNNER_E2E=1
LANGBOT_REGRESSION_DATABASE_URL="$FRESH_DB" uv run pytest -qs tests/e2e/test_knowledge_customer_journey.py
LANGBOT_REGRESSION_DATABASE_URL="$UPGRADE_DB" LANGBOT_LEGACY_ROOT=/path/to/legacy uv run pytest -qs tests/e2e/test_agentic_rag_upgrade.py
LANGBOT_REGRESSION_DATABASE_URL="$THIRD_DB" uv run pytest -qs tests/e2e/test_agentic_rag_compatibility.py
uv run pytest -q tests/integration/persistence/test_retire_agentic_rag.py tests/integration/persistence/test_rag_document_identity.py
uv run pytest -q tools/tests/test_log_scan.py tools/tests/test_log_scan_strict.py tests/unit_tests/provider/test_tool_manager_native.py
uv run python -m tools.runners.log_scan --input "$FRESH_WORK"/*.log --allowlist tools/log_scan_allowlist.yaml --strict --output .qa/knowledge-scan
```
