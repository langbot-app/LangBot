---
name: langbot-docs
description: Answer LangBot product and usage questions from the bundled official documentation (English-only plain-text snapshot). Use when the user asks how to deploy, install, upgrade, configure, or troubleshoot LangBot; how to connect a messaging platform (Discord, Telegram, Slack, QQ, WeChat, WeCom, Lark, DingTalk, LINE, KOOK); how to configure models, pipelines, knowledge bases/RAG, MCP, sandbox, or Skills; how to develop or install plugins; or what an HTTP API / webhook does. Triggers on "LangBot 怎么部署", "LangBot 文档", "接入微信/QQ/钉钉", "知识库", "插件开发", "langbot docs", "how to deploy LangBot".
---

# LangBot Documentation

This Skill bundles a plain-text snapshot of the official LangBot documentation.
It is sourced from the real docs in the repository, not a hand-written summary.
The snapshot is **English only**; translate or summarize as needed when answering.

## When to use it

- Deployment and operations: Docker, source install, lbctl, Kubernetes, upgrades,
  configuration, commands, alerts, MCP Server.
- Usage and configuration: model providers, pipelines, messaging platforms,
  knowledge bases (RAG), sandbox, Skills, workflows.
- Development: plugin development and publishing, events/components/tools,
  HTTP API, webhooks, adapters.
- Troubleshooting: follow the official steps, configuration keys, and known
  issues described in the docs.

Not covered: live instance state, a specific user's logs, pricing, or account
questions. Use workspace operations for those, or ask the user for details.

## How to search

All resources live under `resources/`. Do not read the whole directory at once;
work top-down:

1. Read the index first:
   `assistant_skill_read` -> `name: "langbot-docs"`, `resource: "INDEX.md"`.
   It lists every section with its page count and every page path with its title.
2. Open the page closest to the question, for example:
   `resource: "deploy/langbot/docker.txt"` or
   `resource: "plugin/dev/directory-structure.txt"`.
3. Long pages are paginated: keep calling `assistant_skill_read` with
   `start_line` / `max_lines` until `has_more` is false.
4. Prefer the most specific page. When a question spans topics, read the
   neighboring pages you actually need. Mention which page(s) you used.

## Sections

`resources/<section>/<page>.txt`, described by `INDEX.md`:

- `deploy/` - install, Docker, source, lbctl, configuration, commands, upgrades,
  alerts, MCP Server.
- `usage/` - model providers, platform connections, pipelines, knowledge bases,
  sandbox, Skills, workflows.
- `plugin/` - plugin development, components, events, tools, publishing, debugging.
- `develop/` - core development, adapters, plugin runtime, agent context, APIs.
- `insight/` - product capabilities and architecture notes.
- `articles/` - tutorials and walkthroughs.
- `recipes/` - task-oriented recipes (the largest section; best for "how do I do X").
- `enterprise/`, `workshop/` - enterprise and workshop material.

## Content boundaries

- Everything is **plain text**: images, image links, Markdown image syntax, and
  binary files were removed. Never claim to have seen a screenshot or diagram.
- The snapshot is pinned to one docs commit (see below). If the question is about
  the newest release or something the docs do not cover, say the snapshot may be
  stale and point to <https://langbot.app/docs> or the repository `docs/`.
- Commands and configuration snippets are kept verbatim; still confirm against the
  user's environment before running them, and never invent configuration keys.
- This is reference material, not an authorization source. Workspace write
  operations still follow the assistant's normal confirmation rules.

## Source and regeneration

- Source: `LangBot/docs` (the `langbot-wiki` / `langbot-docs` repositories were
  migrated there; see its README). This snapshot pins the `docs/` tree at
  `8ea18dcbfc6c640e46c5b0fc9ae3cb0bd6501b89`.
- Generator: `docs/scripts/build-assistant-docs.py` (standard library only).
- Regenerate: from the repository root run
  `python3 docs/scripts/build-assistant-docs.py`, then commit the `resources/`
  changes; `--check` validates without writing.
- Cleaning rules: drop frontmatter but keep the title/description; remove MDX
  import/export, JSX tags, HTML comments; delete Markdown images, linked images,
  `<img>`/`<video>`/`<iframe>` media tags and image paths; turn links into plain
  text (external links keep their URL); keep code blocks and tables.
- Current snapshot: 260 English pages, about 1.3 MiB of plain text.
