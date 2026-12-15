---
name: scenario-setup
description: Set up a personal agent, roleplaying companion, team assistant or customer service bot using onboarding presets.
---

# Set up a bot for a scenario

Call `onboarding.scenario.list` and ask which scenario fits. Use its questions rather than guessing a persona, business scope, or human contact. Identify the bot and its chat processor. For a personal agent ask the owner to send a private test message and confirm the exact session. For a team, offer the tested group IDs and a knowledge base; for customer service recommend a knowledge base.

Call `onboarding.scenario.preview`. Explain who can use the bot, what it can change, high-risk examples, unavailable features, and whether other bots are affected. Obtain confirmation. Call `onboarding.scenario.apply` with the same inputs and use its returned `pipeline_uuid`, which may differ from the source. Ask the user to verify by sending a test message.
