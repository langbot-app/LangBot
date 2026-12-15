# Scenario presets

Core loads `templates/onboarding/scenarios/*.yaml` in `order`. The wizard and workspace assistant consume the same list, preview and apply operations. Question keys are also prompt placeholders. Translate labels, highlights, questions and prompts into English, simplified and traditional Chinese, and Japanese. Keep runner, output and policy patches aligned with their runtime schemas. The workspace locale selects the system prompt; other locales fall back to English.

Only `personal-agent` selects workspace operations. The service intersects the exposure-filtered catalog, the editor's permissions and the installed LocalAgent's grants, and applies the risk ceiling. `dangerous` is intentional: show the preview before applying. Require one concrete private session, use it as the bot whitelist and register its owner as a bot admin.

Personal setup creates a non-default processor unless the supplied one is already marked for that bot and not shared. The client must retain the UUID returned by apply. Default route selection excludes dedicated processors. An operator can still explicitly route another bot to one; its own policy then governs that ingress. Review such bindings before enabling the bot. Other scenarios edit in place and warn about shared processors.

Run `pytest tests/unit_tests/api/test_onboarding_presets.py tests/integration/api/test_onboarding_scenarios.py` after changing presets or grants.
