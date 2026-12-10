# Issue 3438 Round 4B — Storage, Skill publication and message policy

## Fixes

| Regression | Evidence on the base revision | Change |
| --- | --- | --- |
| Regional S3 bucket creation | Initializing a provider with an empty Moto account in `eu-west-1` raised `IllegalLocationConstraintException`. | Use the client's region as the location constraint when creating a bucket outside `us-east-1`. The regression reads the bucket location back. The existing suite covers default-region creation and reuse. |
| Non-finite numeric message policies | The API validator accepted the strings `NaN`, `inf` and `1e999` as the maximum reply delay. The runtime passes this delay to `asyncio.sleep`. | Reject non-finite floats during write validation, after numeric conversion and before range comparisons. The regression also checks the diagnostic for negative infinity. |

The CAS and cleanup experiments passed with the existing implementations.

## What the suites check

- **Storage.** Each Hypothesis trace starts with an empty local directory, a fresh Moto bucket and an independent Python map. Both providers receive the same operations. The test checks bytes, overwrites, empty payloads, existence, bounded-read errors and the final contents of every surviving key. The provider interface has no list method. List steps compare filesystem inventory and S3 `list_objects_v2` against the map. A missing read raises `FileNotFoundError` locally and S3 `NoSuchKey`. A missing delete raises locally and succeeds on S3. The test checks these native outcomes and the resulting absence.
- **Paths and media.** Raw local validation rejects out-of-root and NUL-containing paths. At the Workspace storage boundary, traversal components, backslashes, NUL, leading slashes, Unicode and repeated slashes produce distinct object keys and round-trip independently on both backends. On file-backed SQLite, a cursor-write failure after redaction rolls the row back. A retry redacts the owned event once, preserves its external media reference, and leaves an orphan event with no parent run untouched. Inline cleanup expires embedded data in history. Physical media-cache eviction has a separate age and size policy.
- **Skills.** Two repository instances share a file-backed SQLite database. An asyncio event pauses one validated draft before its final CAS. A competing publication or deletion can win during that interval. Tests check the losing conflict, the winner's file bytes, retained revision reads after deletion, and isolation from a same-name Skill in a second Workspace. Generated histories interleave publication, stale-base attempts and deletion across both Workspaces and compare both current revisions after every step. Generated invalid names and resource paths must fail validation and leave the original resource readable. The existing replica integration exercises HTTP conflict mapping.
- **Message policy.** Generated partial bot and route policies select the active access list and replace or inherit its entries. The oracle combines exact IDs, type wildcards, sender wildcards, near misses, list mode, group versus private messages, group prefix selection and command bypass. It checks the drop reason and resulting message text through runtime admission. A second property checks idempotent stored-value coercion, preservation of malformed values and strict write validation.
- **CI selection.** A Skill-only source change now selects `tests/unit_tests/skill/`. Storage and message-policy changes already select the directories containing their new properties.

## Verification

Linux working tree based on `f3493b3a057b26475a36476b8a5d7fb41286be57`, Python 3.14.10, in-tree SDK 0.7.33, Moto 5.2.1 and Hypothesis 6.170.27. Tests used the repository virtual environment. Moto intercepted S3 calls with test credentials. The local sandbox denied the event-loop socket wakeup, so the runs used a temporary `sitecustomize.py` on `PYTHONPATH` that capped selector waits at 1 ms. It changed no repository files or application methods.

```bash
new=(
  tests/unit_tests/storage/test_storage_differential_hypothesis.py
  tests/unit_tests/skill/test_skill_cas_race_hypothesis.py
  tests/unit_tests/pipeline/test_message_policy_hypothesis.py
)
.venv/bin/pytest -q "${new[@]}"
.venv/bin/pytest -q tests/unit_tests/{storage,skill,message_policy} tests/unit_tests/test_skill_*.py \
  tests/unit_tests/{api/test_skill_package_publish,api/service/test_bot_message_policy,persistence/test_bot_message_policy_migration,telemetry/test_message_policy,pipeline/test_bansess,pipeline/test_resprule,pipeline/test_message_policy_hypothesis}.py
.venv/bin/pytest -q -rs tests/integration/skill/test_persistent_skill_replicas.py
.venv/bin/pytest -q tools/tests/test_ci_workflows.py
changed=(tools/ci_core_tests.py src/langbot/pkg/{message_policy/schema,storage/providers/s3storage}.py "${new[@]}")
.venv/bin/ruff check "${changed[@]}"
.venv/bin/ruff format --check "${changed[@]}"
```

| Run | Result |
| --- | --- |
| Three new modules | 18 passed, 1297 warnings in 17.58s |
| New and related unit tests combined | 502 passed, 15 skipped, 3817 warnings in 157.22s. All skips were PostgreSQL migration variants requiring `TEST_POSTGRES_URL`. |
| CI workflow tests | 15 passed in 2.84s |
| Skill and media replica integration | 2 passed, 4 skipped, 593 warnings in 14.09s |
| Ruff | All checks passed. All 6 Python files already formatted. |

Both SQLite replica cases ran. The four PostgreSQL/database and PostgreSQL/MinIO cases skipped because the disposable PostgreSQL URL was absent. Live S3, PostgreSQL RLS, MinIO and separate Core OS processes were outside the verified run.
