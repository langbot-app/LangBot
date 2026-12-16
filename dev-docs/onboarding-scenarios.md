# Scenario presets

Quick Start (`web/src/app/wizard`) and the workspace assistant (`onboarding.scenario.*`, skill `scenario-setup`) use the same list, preview and apply operations. Those operations are served from the YAML files in `src/langbot/templates/onboarding/scenarios/`, loaded in `order`.

## Adding or changing a scenario

A scenario is one YAML file. No code may branch on a preset id: behaviour comes only from declared fields, and `test_behaviour_is_declared_not_keyed_on_preset_ids` fails if a preset id is written in the onboarding service.

| Field | Effect |
| --- | --- |
| `chat_types` | Routes created for the bot (`person`, `group`; group routes reply on @). |
| `requires.owner_binding` | Owner-only: needs one concrete `person_*` session, sets the access-control whitelist to it, adds it as bot admin, uses a dedicated never-default processor, and is the only way to receive `workspace_operations`. |
| `requires.knowledge_base` | `none` / `optional` / `recommended`; the wizard shows the knowledge-base picker unless `none`. |
| `requires.group_allowlist` | The user may limit the bot to chosen groups. |
| `knowledge_only` | Runtime keeps only knowledge retrieval (no tools, platform tools, operations, skills or interactions). |
| `nickname_question` | The answer to that question also triggers group replies as a message prefix. |
| `questions`, `prompt_template` | Question keys are prompt placeholders. Translate labels, highlights, questions and prompts into `en_US`, `zh_Hans`, `zh_Hant` and `ja_JP`. The setup language picks the prompt; it falls back to the workspace language, then to English. |
| `runner_config`, `extensions`, `output_misc`, `message_policy` | Patches validated against their runtime schemas. |
| `workspace_operations` | `{max_risk: read|write|dangerous}` selector, resolved at apply time against the exposed catalog, the editor's permissions and LocalAgent's grants. New operations are picked up automatically. |

Unknown fields are rejected by `test_preset_declares_only_known_fields`. The wizard renders any scenario from these fields. Scenario art falls back to a neutral drawing for an unknown id.

## Checks that keep Quick Start working

- **Core smoke (required merge check):** the `onboarding` required suite runs on every Core change (`--required-suite onboarding`). It covers:
  - every preset against the LocalAgent runner schema and manifest, the pipeline output metadata, the message-policy and extension-preference validators, and the operation catalog;
  - the schema and safety invariants;
  - the "no preset id in code" guard;
  - an HTTP journey that applies all presets plus a synthetic fifth preset built only from flags.
- **Selection:** `tools/ci_core_tests.py` also selects these tests when any schema or service they depend on changes.
- **WebUI:** `web/tests/e2e/wizard-onboarding.spec.ts` includes a scenario the wizard has never seen.
- **Release gate:** `skills/langbot-testing` case `wizard-onboarding-scenarios` (in `langbot-workspace-release-gate` and `eba-release-gate`) runs against a real instance. It checks that every preset the instance serves has a card, and that each one previews, applies and reads back. It is generic over presets.

Run locally:

```bash
uv run pytest --required-suite onboarding tests/unit_tests/api/test_onboarding_presets.py \
  'tests/integration/api/test_onboarding_scenarios.py::test_scenario_http_journey[sqlite]'
```

Dedicated processors: owner-only setup creates a non-default processor unless the supplied one is already marked for that bot and not shared. The client must keep the UUID returned by apply. Default route selection excludes dedicated processors. An operator can still explicitly route another bot to one, and that bot's own policy then governs its ingress, so review such bindings before enabling the bot.
