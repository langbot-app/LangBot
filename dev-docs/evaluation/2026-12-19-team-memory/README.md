# Agent Team project memory calibration

Both readers returned both exact mascot codes in Alpha and returned UNKNOWN in Beta. This is a three-question synthetic integration check. It does not measure general recall quality or establish a cost advantage.

## Frozen inputs

- The [dataset](../../../tools/evaluation/datasets/team_memory_v1.json) contains fictional first-party records, seed 42, two history facts, three ordered questions and separate scoring references. It follows the repository license. The [loader](../../../tools/evaluation/team_memory.py) checks its canonical SHA-256. No external corpus or generative judge is needed.
- Use the Core and SDK sources in the commit containing this report. The base was `397c5c979626062c1f30ef302e6e22c3d290e785`. The in-tree SDK is 0.7.37. Source packages in the same checkout include AgentTeam 1.0.0, CodexAgent 0.1.25, LongTermMemory 0.2.14 and PowerContext 0.1.4. The version strings alone cannot identify these development sources.
- Codex CLI 0.177.4 used its existing account with `gpt-6.3-astra`, low reasoning effort, fresh threads, native memory disabled, read-only local sandbox and the LangBot stdio MCP bridge. Only the isolated test Runner presets approval for acquiring and binding the assigned Box and calling its authorized tools. Per-run CLI timeout was 145 seconds. No additional token cap or sampling controls were set.
- A single local ONNX Runtime 1.32.0 service ran all-MiniLM-L6-v2 on CPU, 384 dimensions, unit normalization. Model SHA-256 was `4f148ba8ae9c2c7fbee4af2b132db8d06c6a6545b47fc83bbb98c3d22b8393e6`. LongTermMemory used Chroma 1.5.9 vector retrieval. PowerContext Server 1.6.3 used SQLite and explicit vector search. Both requested the same question and at most two hits. Automatic recall and additional Source capture were off.
- The Writer saved the two ordered records through the installed plugin. Each Reader received one question on a fresh card with its own Docker Box and no history handoff. Only the project and plugin configuration determined access. Task input checks excluded both codes. Exact scoring trims surrounding whitespace and preserves case and punctuation.

## Observations

| Case | LongTermMemory, seconds | PowerContext, seconds | Outcome in both arms |
| --- | ---: | ---: | --- |
| Setup | 43.67 | 40.05 | Two writes |
| alpha-spring | 33.73 | 40.14 | Spring first, correct |
| alpha-winter | 40.81 | 37.65 | Winter first, correct |
| beta-spring | 46.20 | 34.39 | No hits, UNKNOWN |

See [LongTermMemory](ltm.json) and [PowerContext](pc.json) for ordered hits, hashed references, CLI trace digests, responses, timing and usage. History indexes are zero-based. The other project caused one filtered Chroma query. PowerContext stopped at an unbound scope without creating one or embedding the question. Each positive query reached the vector service exactly once. The arms ran concurrently. Times include dispatch.

Including setup, the CLI recorded at least 203,285 and 216,423 tokens respectively. These sums count each response ID once, including cached input. Final answer usage was missing. They exclude embedding compute and failed setup attempts. No complete cost, savings or ranking can be inferred.

## Failed attempts and calibration controls

1. An initial fixture looked up the Agent-only Runner in the event processor catalog. Both arms stopped before dispatch. The fixture now uses the official Agent Runner ID.
2. Both first real writers reported blocked Box acquisition under non-interactive approvals. Their cards finished but nothing was saved. The test grants only the three MCP operations described above and still checks the final answer separately from terminal status.
3. In the independent random-name acceptance test, both arms passed four cards each. The new reader saw ABSENT for the writer's file but returned the random name after tool use. A second project returned UNKNOWN. With automatic recall enabled each reader received the fact once and returned the exact name without a tool call. The per-plugin automatic context budget is 1,200 UTF-8 bytes including its wrapper. The eight-card deterministic suite per backend also covers the reverse combination, revocation and private cards.
4. Both initial sample writers interpreted a blanket prohibition on exec as excluding the CLI's own MCP invocation wrapper. Neither saved a record. Both attempts were discarded before any questions. The prompt now permits the tool wrapper and forbids shell commands. The table includes only the new clean paired run. These setup failures are distinct from scored answers.

## Reproduction at the recorded revision

The live commands below used the former Python Codex Runner and its matching SDK. Use the historical checkout for that experiment. The current offline suite is `tests/manual/agent_team_memory.py`.

Use a private test account and an isolated Linux checkout. The live test invokes a metered model. Provide Docker with a cached `python:3.12-alpine` image, the coordinated Core and SDK development environment, the cached Chroma ONNX weights, and a dedicated, authenticated Codex CLI. Use a disposable PowerContext data directory. The fixture checks installed HTTPX compatibility and omits that dependency from the offline test archive only. The production manifest is unchanged by this staging step.

Start the embedding service from an empty private directory with this checkout on PYTHONPATH. Keep the command running while testing.

```sh
python -m tools.evaluation.team_memory_embeddings
```

In another terminal start the isolated PowerContext service with its own empty HOME and XDG directories. Run no other users against either listener.

```sh
export POWERCONTEXT_SERVER_DATABASE_KIND=sqlite
export POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL=openai:all-MiniLM-L6-v2
export POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BASE_URL=http://127.0.0.1:15989/pc/v1
export POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION=384
export POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_SEND_DIMENSIONS=false
export POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID=openai-all-minilm-l6-v2-384-unit-v1
powercontext server run --host 127.0.0.1 --port 15988 --no-env-file
```

Run these commands from the checkout.

```sh
python -m unittest tools.tests.test_public_evaluation_team_memory
export LANGBOT_PERMISSION_E2E=1 POWERCONTEXT_TEST_SERVER_URL=http://127.0.0.1:15988
export LANGBOT_TEAM_LIVE=1
LANGBOT_TEAM_SCENARIO=acceptance python -m pytest -s tests/manual/agent_team_live.py
LANGBOT_TEAM_SCENARIO=sample python -m pytest -s tests/manual/agent_team_live.py
python -m tools.evaluation.team_memory_report "$INSTANCE" "$TEST_TRACE_DAY" "$EMBED_LOG" "$OUT_JSON"
```

Repeat the last command per sample instance. Use the printed PERMISSION_E2E_ARTIFACTS directory, the test CLI session day directory, the embedding service's embedding-calls.jsonl and a fresh output path. The reader matches the exact CLI session UUID from each completed test run. Raw sessions, API configuration and databases stay private. The separate deterministic suite is `tests/manual/agent_team_memory.py` and uses a fixed embedding fixture for Chroma.

The harness saves an unknown submission receipt before dispatch and a final receipt per card. After interruption, check the original card, schedule, run and backend before taking any action. Re-run reporting on a complete arm without dispatching again. For an incomplete arm retain the original artifacts and repeat the entire affected arm in a fresh project with `-k ltm` or `-k powercontext` after reconciliation. Never append new writes to an uncertain history.
