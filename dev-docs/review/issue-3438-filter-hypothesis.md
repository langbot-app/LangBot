# Issue #3438 Phase 1: metadata filter differential prototype

Phase 1 established seven findings. The follow-up fixes six and retains two strict
xfails for the pgvector SQL NULL drift. The table records the original failures
so each fix can be traced to its counterexample.

Chroma translates canonical conjunctions once for vector, full-text, hybrid,
list, and deletion paths. Match-none returns before calling the client.
Match-all deletion removes IDs in batches and updates the full-text index while
retaining the collection. Qdrant uses closed numeric ranges for float equality
and ORs equality conditions when a membership list needs float comparisons.
Valkey short-circuits empty positive membership, omits empty negative membership,
and reserves an encoded token for an empty file ID. Its deletion guard still
requires a usable predicate. Existing empty file IDs need to be written again
to populate the new indexed token.

The suite uses an independent Python truth evaluator, real Chroma and Qdrant
adapters/clients, and pgvector's SQLAlchemy predicates executed on SQLite. It
compares complete ID sets for search/list and surviving IDs after deletion,
with result limits above the corpus size. Deterministic generated corpora include
missing fields, numeric boundaries, Unicode, punctuation, and workspace/file pairs.
The Oracle treats an absent field as matching `$ne`/`$nin`, following the observed
Chroma/Qdrant behavior; the public canonical contract does not explicitly settle
this point. SQL NULL differences are therefore semantic drift, not proof that SQL
violates an agreed missing-field specification.

## Original counterexamples and disposition

`r0` denotes the only record unless otherwise stated. Each failure was observed
before the adapter changes. Only the two SQL NULL cases remain strict xfails.
Locations below are relative to `src/langbot/pkg/vector/vdbs/`.

| Finding | Minimal counterexample | Oracle expectation | Original result | Original product location | Status |
| --- | --- | --- | --- | --- | --- |
| Chroma rejects top-level AND | Filter `{"workspace_id":"","file_id":""}`; rows are the Cartesian product of workspace/file values `""` and `"!"`, all with `score=0` | Query/list returns the single `("", "")` row; delete removes only it | `ValueError: Expected where to have exactly one operator` in all three paths | `chroma.py:161`, `:383`, `:405` | Fixed |
| Chroma rejects multiple operators on one field | `r0={"file_id":0}`, filter `{"file_id":{"$gte":0,"$lte":0}}` | Query/list returns r0; delete removes it | `ValueError: Expected operator expression to have exactly one operator` | `chroma.py:161`, `:383`, `:405` | Fixed |
| Chroma rejects empty membership lists | `r0={"file_id":0}`, filter `{"file_id":{"$in":[]}}` or `$nin:[]` | `$in`: no matches/no deletion; `$nin`: r0 matches/is deleted | `ValueError: Expected where operand value to be a non-empty list` | `chroma.py:161`, `:383`, `:405` | Fixed |
| Chroma rejects match-all deletion | `r0={"file_id":"0"}`, filter `{}` | Delete r0, leaving no rows | `ValueError: Expected where to have exactly one operator, got {}`; pre-delete `get` rejects it | `chroma.py:383`, `:385` | Fixed |
| Qdrant rejects float equality | `r0={"score":0.0}`, implicit equality filter `{"score":0.0}` | r0 matches | Pydantic `ValidationError`: `MatchValue` accepts bool/int/string, not float | `qdrant.py:19` | Fixed |
| SQL NULL negative-predicate drift | Missing `file_id` stored as SQL NULL; `{"file_id":{"$ne":"0"}}` or `{"file_id":{"$nin":["0"]}}` | r0 matches under the stated Oracle | SQL returns no IDs; Chroma/Qdrant return r0 for an absent field | `pgvector_db.py:92`, `:104` | Retained |
| Valkey loses empty string membership | For `r0={"file_id":""}`, compare `$in:[]` with `$in:[""]`, and likewise `$nin` | `$in`: false versus true; `$nin`: true versus false | Both compile to `@file_id:{}` (or `-@file_id:{}`). Identical queries cannot preserve both truth values | `valkey_search.py:322-326` | Fixed |

Hypothesis shrank the workspace example to `workspace="", file_id="", scores=[0]`
and Qdrant float equality to `value=0.0`. The original Valkey token round-trip
property shrank to `values=[], op="$eq"` (scalar fallback `""`), producing no
recoverable token. Its permanent repro demonstrates the underlying collision
between the empty list and a singleton empty string, without assuming server
parser behavior. Other rows are explicit minimal seeded repros, not claimed
Hypothesis shrink results. The minimal examples are retained explicitly to avoid
repeating slow shrinking of already established failures.

## Verification

The full vector unit suite reported **216 passed, 0 failed, 2 xfailed** in
15.12 seconds. The standalone Hypothesis suite reported **79 passed, 0 failed,
2 xfailed** in 14.92 seconds. The existing Chroma full-text and hybrid integration suite
reported **5 passed** in 5.46 seconds. Ruff lint and format checks passed.

```bash
UV_CACHE_DIR=/tmp/langbot-3438-uv uv run --no-sync pytest tests/unit_tests/vector/ -v
UV_CACHE_DIR=/tmp/langbot-3438-uv uv run --no-sync pytest tests/integration/vector/test_chroma_fulltext_hybrid.py -q
UV_CACHE_DIR=/tmp/langbot-3438-uv uv run --no-sync ruff check src/langbot/pkg/vector/ tests/unit_tests/vector/
UV_CACHE_DIR=/tmp/langbot-3438-uv uv run --no-sync ruff format --check src/langbot/pkg/vector/ tests/unit_tests/vector/test_vdb_filter_hypothesis.py
```

The full unit and Chroma integration commands ran in the sandbox with a temporary
`PYTHONPATH=/tmp/langbot-3438-test-env`. Its `sitecustomize.py` capped selector
waits at 5 ms so thread completions could wake the event loop. The normal full
unit command without it stalled in an existing manager test.

## Verification scope

- Generated workspace/file pairs pass Chroma and Qdrant search, list, and
  deletion checks. The SQL isolation check applies the actual
  `PgVectorDatabase._scope_conditions` before executing the predicates on SQLite.
- pgvector keeps its existing SQL three-valued logic for negative predicates.
  Adding NULL matches would expand the rows eligible for existing filtered
  deletes. The canonical contract needs to settle missing-field semantics first.
- Milvus checks literal preservation, alias mapping, operators, AND composition,
  empty sets, and unsupported-field removal. Valkey checks TAG encoding round
  trips, numeric range boundaries, and unsupported-field removal. Neither has a
  live server in this prototype. Valkey emits numeric ranges for `file_id` even
  though it is TAG-indexed (`valkey_search.py:68`, `:328-334`); server acceptance
  and semantics remain unverified. Passing range syntax checks do not certify it.
- SQLite checks relational predicates, not PostgreSQL vector operations, RLS,
  locale/collation, or a complete pgvector adapter session. The surrogate table
  retains metadata/tenant columns and primary key; vector payload is inert TEXT
  and its PostgreSQL dimension constraint is omitted.
- SeekDB unit tests cover the adapter without a live SeekDB engine. No claim
  covers remote engines or large-scale pagination/ANN behavior.
- A test-only periodic timer and explicitly owned executor keep asynchronous
  thread results and cleanup progressing under this sandbox's restricted socket
  wakeups. Adapter methods, client methods, and SQL execution are not mocked.
