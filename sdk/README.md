<div align="center">

<h1>LangBot Plugin Infra</h1>

<p>Plugin SDK, CLI, Plugin Runtime and Box sandbox runtime for <a href="https://github.com/langbot-app/LangBot">LangBot</a>.</p>

[![PyPI](https://img.shields.io/pypi/v/langbot-plugin)](https://pypi.org/project/langbot-plugin/)
[![Python](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache--2.0-green.svg)](LICENSE)

English / [简体中文](README_CN.md)

[Documentation](https://langbot.app/docs/zh/plugin/dev/tutor) ·
[Plugin Market](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=sdk_readme_space) ·
[LangBot](https://github.com/langbot-app/LangBot)

</div>

## Overview

This package is the shared infrastructure powering LangBot's plugin and
sandbox subsystems. Its source lives in
[`sdk/`](https://github.com/langbot-app/LangBot/tree/master/sdk) of the LangBot
repository. It is published to PyPI as the single
[`langbot-plugin`](https://pypi.org/project/langbot-plugin/) package and ships
three things:

- **Plugin SDK & CLI** (`lbp`) — Python APIs, base classes and the `lbp`
  command for scaffolding, building, debugging and publishing plugins.
- **Plugin Runtime** (`lbp rt`) — the host process that discovers, installs and
  runs plugins, bridging them to LangBot over stdio or WebSocket.
- **Box Runtime** (`lbp box`) — the code-sandbox service backing LangBot's Box
  subsystem, executing untrusted code via Docker / nsjail / E2B backends. An
  explicit, non-sandboxed `host` backend is available for trusted local
  development only.

LangBot depends on this package as the pinned `langbot-plugin==<x.y.z>` in its
`pyproject.toml`; the canonical version lives in `sdk/pyproject.toml`.

> The **Runtime** component (`src/langbot_plugin/runtime/`) is licensed
> separately under **AGPL**; everything else in this package is **Apache 2.0**.
> See [`src/langbot_plugin/runtime/README.md`](src/langbot_plugin/runtime/README.md).

## Install

```bash
pip install langbot-plugin
# or, recommended
uv tool install langbot-plugin

lbp --help
```

## CLI at a glance

| Command | Purpose |
| --- | --- |
| `lbp init <name>` | Scaffold a new plugin project |
| `lbp comp <Type>` | Generate a component (Command / Tool / EventListener / KnowledgeEngine / Parser / Page / Webhook) |
| `lbp run` | Run / remote-debug a plugin against a running LangBot |
| `lbp build` | Package the plugin into a distributable zip |
| `lbp publish` | Publish to the LangBot Plugin Market |
| `lbp login` / `lbp logout` | Authenticate with your LangBot account |
| `lbp rt` | Launch a standalone Plugin Runtime (control `5400`, debug `5401`) |
| `lbp box` | Launch a standalone Box sandbox runtime (default port `5410`) |
| `lbp ver` | Print the CLI / package version |

## Component types

Plugins extend LangBot through six component types, scaffolded with
`lbp comp <Type>`:

- **Command** — user-triggered actions (e.g. `!weather tokyo`)
- **Tool** — LLM-callable functions for AI agents
- **EventListener** — handlers for message-pipeline events
- **KnowledgeEngine** — custom knowledge-base retrieval for RAG
- **Parser** — custom message / content parsing
- **Page** — custom web page embedded in the LangBot admin panel
- **Webhook** — public HTTP URL that receives pushes from external systems

## Runner Runtime

The SDK provides Runner component definitions, protocol entities, runtime
dispatch and run-scoped Host APIs. Use `RunnerAPIProxy` to read history,
events, state and the run ledger. Runners declaring `capabilities.steering`
can receive follow-up input with `steering_pull`.

For external coding agents, migrate to the [lbctl Runtime](https://langbot.app/docs/en/deploy/lbctl).
The retired Python Runners' `agent_tools.coding_relay`, `daemon`,
`runtime_support`, `local_inputs` and `local_outputs` modules have been removed.
The SDK no longer provides SSH tunnel configuration. Existing Runner plugins
can keep using `AgentRunMCPAccess` with local stdio or HTTP, including gateway
mode. Replace `location="remote-ssh"` with an explicit HTTP transport and a
reachable `bridge_public_url` or `gateway_public_url`. Keep credentials scoped
to the current run.

Runner delivery remains backward compatible: `steering_pull()` consumes inputs
by default; `claim=True` opts into leased delivery and requires `steering_ack()`.
Acknowledgement and recovery control calls can finish after the source execution
deadline, subject to Host authorization. `run.cancelled` is a terminal result.

Runners that implement checkpoint recovery declare `spec.resume: true`. Runtime
advertises it through descriptor metadata, which older Hosts can ignore without
rejecting the existing capability schema. A Host retry/resume returns a new run
ID with a fresh deadline and current resource grants; an externally queued run
retains requeue semantics. Resume receives bounded source events in
`ctx.runtime.metadata["recovery"]`; it must restore committed work or fail rather
than silently restart. The cursor fences the latest committed source result and
does not rewind external effects. This is at-least-once delivery, not a promise
of exactly-once tool execution.

## ExecutionAPI 操作一览与作用域说明

LangBot Core 通过统一的 `ExecutionAPI` facade 暴露 80 项核心业务能力。插件与 Agent Runner 统一经由该 facade 与 SDK 入口访问。

- **通用执行入口**: `api.execution.invoke(operation_id, **arguments)` 与 `api.execution.stream(...)`。
- **Box 沙箱代理扩展**: `LangBotAPIProxy` 现已提供 `@run_scoped` 的 `bind_box`, `import_box_attachments`, `export_box_files`。
- **完整清单与作用域契约**: 详见 [docs/execution_api.md](docs/execution_api.md)。

## Documentation

- Plugin development tutorial — https://langbot.app/docs/zh/plugin/dev/tutor
- Debugging the Runtime / CLI / SDK — https://langbot.app/docs/zh/develop/plugin-runtime
- Dev environment setup — https://langbot.app/docs/zh/develop/dev-config
- ExecutionAPI 操作一览与作用域说明 — [docs/execution_api.md](docs/execution_api.md)

## License

Apache 2.0, except the Plugin Runtime (`src/langbot_plugin/runtime/`) which is
AGPL. See [LICENSE](LICENSE) and the
[Runtime README](src/langbot_plugin/runtime/README.md).
