# Issue #3438 Phase 3: fault injection and malformed documents

This candidate has tests for Core's document handoff and real mock-backend HTTP
calls, but **parser/chunker and HTTP amplification acceptance is incomplete**.
An outside-sandbox run subsequently confirmed hidden embedding retry amplification
for 429 and 503. This working tree fixes the requester and adds focused regression
tests; the mock implementation and real HTTP test file are unchanged. There are
no strict xfails for unconfirmed defects or environment restrictions.

Candidate: `b28156ec6f122322635f12532428f6475aff4166`, branch
`qa/issue-3438-phase3`. Linux, Python 3.14.10, the supplied `.venv`, in-tree SDK.
No live provider credentials, external databases or customer data are used.

## What the candidate actually implements

`tools/entrypoints/mock_llm.py` and `tools/mock-backends.md` do not exist here.
The current CLI is `tools/runners/mock_llm.py`, implementation
`tools/base/fake_llm.py`, documentation `tools/docs/mock-backends.md`.

Core `src/langbot/pkg/rag/` contains no PDF/Markdown/HTML/EPUB/CSV/plain-text
extractor, encoding detector or document chunker. In
`knowledge/kbmgr.py::_store_file_task`, Core loads bytes and passes them to
`plugin_connector.call_parser`; `_ingest_document` passes the parser result and
storage handle to the engine. ZIP extraction is Core-owned. The
`plugins/KnowledgeEngine/` directory (indeed the entire `plugins/` tree) is absent
from this checkout. Installed third-party decoding libraries do not constitute a
LangBot parser implementation. Parser/chunker testing requires the candidate
plugin sources and their own dependencies; an unrelated `/tmp` checkout was not
used as a substitute for this candidate.

## Added tests

`tests/unit_tests/rag/test_rag_edge_files_hypothesis.py`:

- Sixteen fixed files: empty/truncated/corrupt PDF, zero-byte text, UTF-8 BOM,
  UTF-16, GBK, Shift-JIS CSV, mixed-encoding Markdown, NUL, UTF-8 surrogate bytes,
  2,000 nested unclosed HTML tags, malformed HTML, a 65,537-byte unbroken line,
  truncated EPUB and an empty EPUB ZIP.
- Thirty deterministic Hypothesis examples hand arbitrary bounded bytes across
  the real Core parser RPC boundary, then ingest a separate sentinel document.
  Assert unchanged bytes, separate parser results and cleared active-task state.
- The same sixteen files exercise a parser RPC `ValueError`: it propagates,
  no engine call follows, recovery uploads remain and state becomes interrupted.
  This deliberately models an ambiguous RPC outcome, consistent with
  `tests/integration/persistence/test_rag_interrupted_ingestion.py`.
- Twenty-five deterministic malformed ZIP examples invoke Core's real ZIP reader
  and assert `BadZipFile`, upload cleanup and no extracted objects. A separate
  successful ZIP case checks distinct extracted bytes through real offloading.
- Explicit skipped acceptance for missing real parser/chunker sources. The corpus
  and handoff tests do **not** establish decoding correctness, valid UTF-8 output,
  bounded chunks, resource limits, parser termination or parser temp-file cleanup.
  Storage, RPC and status collaborators are mocks, not persistence acceptance.

`tests/unit_tests/provider/test_mock_llm_fault_amplification.py`:

- Starts the real CLI subprocess with `--host 127.0.0.1 --port 0 --state-file`,
  custom `--scenarios` JSON and a JSONL `--record`. Cleans up the process on exit.
- Exercises Core RuntimeProvider → LiteLLMRequester → LiteLLM → HTTP. Counts
  recorded requests for permanent 429/503 and recovering 429/503, streaming and
  nonstreaming: zero retries permits one request; two retries permit three;
  recovery on attempt two uses exactly two.
- Permanent/recovering SSE disconnect plus custom third-chunk disconnect and
  300 ms stall: five configured retries must still yield only one wire attempt
  once partial progress has occurred, with no final success chunk.
- Embedding 429/503 with both retry knobs zero must yield one wire attempt.
  The outside-sandbox run confirmed three wire requests for each status before
  the fix (expected one). These assertions remain intact for post-fix acceptance.
- Four socket-free checks exercise the real SSE writer and recovery-counter/JSONL
  methods. These establish framing and counter behavior only, not client retries.

## Findings and limitations

| Item | Evidence / exact boundary | Status |
| --- | --- | --- |
| Parser and chunker sources unavailable | No `plugins/` tree; `kbmgr.py::_store_file_task` delegates via `call_parser` | Missing acceptance dependency, not a parser bug |
| Loopback sockets denied | CLI startup fails in `socket.socket()` with `PermissionError: [Errno 1] Operation not permitted` | All 16 HTTP tests explicitly skipped; no retry-storm conclusion |
| ZIP thread offload cannot finish in sandbox | Even `timeout 4s .venv/bin/python -c 'import asyncio; print(asyncio.run(asyncio.to_thread(lambda: 1)), flush=True)'` exits 124; thread completion requires event-loop socket wakeup | Successful ZIP case skipped after a socket permission check; malformed ZIP cases run without offloading |
| Embedding zero-retry behavior | User-reported outside-sandbox 429 and 503 tests each failed with `zero retry configuration produced 3 HTTP attempts (assert 3 == 1)` | Confirmed bug; requester fixed, post-fix loopback acceptance still required |
| Partial SSE event injection unavailable | `fake_llm.py::Handler.stream_response` writes a complete `data: ...\n\n` event before checking `disconnect_after_chunks` | Gap: can cut an answer/tool argument between events, cannot cut JSON/UTF-8/event bytes mid-frame |
| Retry-After behavior unavailable | `Handler.json_response` / scenario controls do not provide configurable response headers | Gap: 429/503 deterministic; Retry-After pacing untested |
| IM duplicate delivery unavailable | This server exposes model/embedding HTTP endpoints, not IM ingress or delivery acknowledgements | Needs platform event replay and a delivery sink; repeated LLM requests alone cannot establish IM deduplication |

An unreachable configured stream position produces no fault, as already described
in `tools/docs/mock-backends.md`; tests inspect actual `faults` rather than counting
configuration as injection. The first role event counts as stream chunk one.
A `response_complete` server record alone does not prove client consumption.

## Confirmed embedding retry bug and fix

Chat calls suppress nested retries through `num_retries=0` / `max_retries=0`
when the Host owns the retry budget, and the pooled OpenAI client is constructed
with `max_retries=0`. Embeddings have no Host `CallState` retry loop. They used
`_build_common_args(..., include_retry_params=False)` and called
`aembedding(**args)` directly, omitting requester-configured retry defaults.
Even explicit zero values in call arguments were insufficient: the installed
LiteLLM `OpenAIChatCompletion.embedding` evaluates
`max_retries or litellm.DEFAULT_MAX_RETRIES`, converting zero to two, and then
assigns that default to a supplied SDK client's `max_retries`. That gives one
initial request plus two hidden retries. Merely forwarding a zero-retry SDK
client would still allow this assignment to reintroduce the bug.

`invoke_embedding` now forwards requester retry settings before model and call
arguments (call arguments win within each key). For resolved OpenAI routing,
`max_retries` selects the SDK budget, falling back to `num_retries`, then zero.
It uses LiteLLM's client factory to preserve credential resolution, TLS/session
settings and cached transport ownership. A request-local facade absorbs
LiteLLM's retry-setting assignment while delegating both `post` and `embeddings`
to the configured SDK client. A caller-supplied OpenAI client is copied with
`with_options(max_retries=...)`; its transport remains shared and the original
client is unchanged. Other providers retain native LiteLLM routing and clients,
including the existing `ollama_chat` to `ollama` embedding fallback. No global
LiteLLM retry defaults are modified.

`tests/unit_tests/provider/test_embedding_retry_forwarding.py` covers zero and
nonzero budgets, requester/model/call precedence, forwarding and facade behavior,
and native Ollama/Cohere routing. Six cases execute the real LiteLLM OpenAI
embedding adapter and OpenAI SDK through `httpx.MockTransport`: 200, 429 and 503,
each with default and explicit float encoding. They assert one transport call,
normal vector extraction, and that a caller-owned five-retry client is unchanged
while the request uses zero. Executor dispatch and SDK platform-detection thread
offload are bypassed only in these socket-free tests; the real HTTP tests remain
the full-loop acceptance path.

## Validation


Use the local LiteLLM cost map to prevent network lookup during import:

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True timeout 29s .venv/bin/pytest \
  tests/unit_tests/rag/test_rag_edge_files_hypothesis.py \
  tests/unit_tests/provider/test_mock_llm_fault_amplification.py -q --tb=short

.venv/bin/ruff check \
  tests/unit_tests/rag/test_rag_edge_files_hypothesis.py \
  tests/unit_tests/provider/test_mock_llm_fault_amplification.py
.venv/bin/ruff format --check \
  tests/unit_tests/rag/test_rag_edge_files_hypothesis.py \
  tests/unit_tests/provider/test_mock_llm_fault_amplification.py
```

Original pre-fix sandbox result: **38 passed, 18 skipped, 14 dependency warnings in 6.48 seconds**.
Ruff check passed; format check reported both files already formatted.
The 18 skips comprise 16 HTTP cases, one ZIP offload case and one missing-plugin
acceptance case. Skips are unverified acceptance, not passes. Full parser/chunker acceptance needs candidate plugin sources; HTTP
acceptance needs a Linux test runner allowing loopback sockets.

Post-fix validation on the same candidate SHA with working-tree changes (Linux,
Python 3.14.10, supplied `.venv`, in-tree SDK):

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True .venv/bin/pytest \
  tests/unit_tests/provider/test_embedding_retry_forwarding.py \
  tests/unit_tests/provider/test_litellmchat.py::TestInvokeEmbedding \
  tests/unit_tests/provider/test_mock_llm_fault_amplification.py -q --tb=short

LITELLM_LOCAL_MODEL_COST_MAP=True timeout --signal=INT --kill-after=5s 45s \
  .venv/bin/pytest tests/unit_tests/provider/ -q --tb=short

.venv/bin/ruff check src/langbot/pkg/provider/modelmgr/requesters/litellmchat.py \
  tests/unit_tests/provider/test_embedding_retry_forwarding.py
.venv/bin/ruff format --check src/langbot/pkg/provider/modelmgr/requesters/litellmchat.py \
  tests/unit_tests/provider/test_embedding_retry_forwarding.py
.venv/bin/python scripts/gates/check_module_graph.py
```

- Focused result: **19 passed, 16 skipped, 14 warnings in 6.26 seconds**.
  All 14 new regression cases passed, as did the existing basic embedding case
  and four socket-free mock-backend cases. All 16 real HTTP cases skipped because
  loopback sockets are forbidden; post-fix full HTTP acceptance is unverified.
- Full provider run: **877 collected, first two tests passed, then stalled** at
  `requesters/test_nvidiachatcmpl.py::test_nvidia_provider_routes_through_litellm`.
  The original unbounded command was interrupted. The bounded retry exceeded
  45 seconds and its 5-second interrupt grace, exiting **137** after forced
  termination. No completed suite summary or full-suite pass is claimed.
  An isolated rerun reproduced the stall; an 8-second faulthandler dump showed
  an idle executor worker and the event loop waiting in `selectors.select`,
  consistent with the sandbox's blocked thread-completion wakeups. This is an
  existing chat-path test, before the embedding regression cases are reached.
- Ruff lint passed; format check: **2 files already formatted**. Ruff applies to
  the two touched Python files; this Markdown report is outside its scope.
- Module graph gate and `git diff --check` passed.

The real HTTP test file remains unchanged (SHA-256
`15f83bddac5661bd166e50c90569e8481868e2f1ba42a8ee75a9b3cb40703720`).
Run all 16 HTTP cases and the full provider suite outside this sandbox before
claiming complete acceptance. Parser/chunker limitations above remain unchanged.
