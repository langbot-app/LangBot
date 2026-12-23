# LangBot Skills

This directory is the **single source of truth** for LangBot's agent skills —
reusable, on-demand instruction packs for AI agents (Claude Code, Codex, Cursor,
and LangBot's own Local Agent) working with the LangBot ecosystem.

> These skills were consolidated here from the former `langbot-app/langbot-skills`
> repository (now archived). Documentation and the landing page link here; do not
> re-copy skill content elsewhere — link to this directory instead.

> **Helping someone set up a chat bot?** You don't need anything in this
> directory. Start from <https://langbot.app/llms.txt>, then manage the instance
> with the [`lbctl`](https://github.com/langbot-app/langbot-cli) CLI or the
> instance's MCP server ([`langbot-mcp-ops`](skills/langbot-mcp-ops)). The other
> skills here are for developing, testing and deploying LangBot itself.

## Skill catalog

| Skill | What it covers |
| --- | --- |
| [`langbot-dev`](skills/langbot-dev) | Core backend + web frontend development (Quart, Vite, API, migrations, MCP server) |
| [`langbot-plugin-dev`](skills/langbot-plugin-dev) | Plugin components, Workspace/platform API catalogs, permissions, debugging, publishing |
| [`langbot-deploy`](skills/langbot-deploy) | Docker / Compose / Kubernetes deployment, config.yaml, Box runtime, global API key |
| [`langbot-testing`](skills/langbot-testing) | Agent and Browser (WebUI) QA cases, fixtures, and troubleshooting (the `bin/lbs` CLI) |
| [`langbot-env-setup`](skills/langbot-env-setup) | Local dev/test environment, browser access, OAuth, proxy, startup |
| [`langbot-mcp-ops`](skills/langbot-mcp-ops) | Operating a LangBot instance through its MCP server (`/mcp`) |
| [`langbot-space-ops`](skills/langbot-space-ops) | Browsing the LangBot Space marketplaces through the Space MCP server |
| [`langbot-eba-adapter-dev`](skills/langbot-eba-adapter-dev) | Building platform adapters for the Event-Based Agents architecture |
| [`langbot-skills-maintenance`](skills/langbot-skills-maintenance) | Adding, deduplicating, and auditing skills in this directory |

`skills.index.json` is the machine-readable index (regenerate with `bin/lbs index`).

## Quick start (for an AI agent)

1. Read this README, `AGENTS.md`, and `docs/user-guide.md` to understand the layout.
2. Read `skills/.env` for shared local defaults. On a new machine, copy
   `skills/.env.example` to `skills/.env.local` (gitignored) and override
   machine-specific values there. Never commit secrets.
3. Pick the smallest relevant skill from the catalog above and follow its
   `SKILL.md`.

## The `lbs` CLI

`lbs` is the Agent and Browser (WebUI) QA entrypoint. Use it to plan and run
browser workflows and Agent scenarios such as Debug Chat, and to collect
case-specific evidence. It uses the Python `mock_llm` and `log_scan` tools for
fake provider setup and backend log analysis.

Use the [backend regression tools](../tools/README.md) for Core smoke,
backend load and regression, control-plane checks, and standalone log scans.

The CLI requires Node >= 22.6. The
`bin/lbs` wrapper is a generated local entrypoint; on a fresh checkout, run
`npm run bootstrap` once if it is missing. `npm install` also regenerates it via
the `prepare` script.

```bash
npm run bootstrap    # create bin/lbs if missing
bin/lbs validate     # validate skills/cases/troubleshooting structure
bin/lbs index        # regenerate skills.index.json
bin/lbs env show     # inspect resolved env defaults (redacted)
bin/lbs env doctor   # diagnose local environment readiness
bin/lbs case list --ready
bin/lbs test plan <case-id>
bin/lbs suite plan browser-smoke
bin/lbs suite plan langbot-debug-chat-load-gate
```

## Maintenance rule

When a LangBot / LangBot Space **API, Application API operation or MCP tool
changes**, the corresponding skill here MUST be updated in the same change. See
the Unified API rules in the repository root `AGENTS.md`.
