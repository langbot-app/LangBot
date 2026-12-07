---
name: langbot-plugin-dev
description: Build a LangBot plugin for the user in the sandbox and install it into this Workspace — when no marketplace plugin or workflow does what they need. Covers choosing components (EventListener, Command, Tool, Runner, KnowledgeEngine, KnowledgeRetriever, Parser, Page, Webhook), the plugin APIs (models, messages, platform, Workspace operations, storage), permissions, building the .lbpkg and installing it. Triggers on "写一个插件", "做个插件", "自定义插件", "build a plugin", "plugin that ...".
---

# Building a plugin for the user

Use this only when the need cannot be met by an existing marketplace plugin (`plugin.marketplace.search`)
or by a workflow. Say so first and let the user choose. Building needs the sandbox; without one, say
that an administrator can enable it and offer what you can do without.

## Flow

1. **Agree on the behaviour**: what triggers it, what it does, which settings the user fills in later
   (tokens and other secrets are settings, never code).
2. **Read the docs you need** from the `langbot-docs` Skill before writing code; do not guess SDK
   signatures. Start with `plugin/dev/tutor.txt`, `plugin/dev/directory-structure.txt`, the page of
   each component under `plugin/dev/components/`, and the API pages under `plugin/dev/apis/`
   (`common`, `messages`, `platform`, `workspace`, `pipeline-events`, `agent-run`). Then read this
   Skill's `resources/sdk-pitfalls.md`: verified mistakes and working patterns.
3. **Scaffold and write** in `/workspace/projects/<name>`:
   `python3 -m venv .venv && . .venv/bin/activate && pip install langbot-plugin`, then `lbp init`
   (its prompts are interactive: pass the answers through stdin). Fill in the manifest and components.
4. **Check** what you can: `python -m py_compile` on every file, run pure functions with sample input.
   You cannot run the plugin against this Workspace from the sandbox: say what you tested and what not.
5. **Build and install**: `lbp build`, `export_files` the `.lbpkg`, check it with
   `plugin.install.artifact.preview`, then propose `plugin.install.artifact`. After the install task,
   the member confirms permissions (`plugin.permissions.get` / `plugin.permissions.update`); fill
   non-secret settings with `plugin.config.update` and send the user to the plugin page for secrets.
6. **Hand over**: the files stay in the sandbox; tell the user how to enable the plugin where it is used
   (on the bot or pipeline) and how to try it.

## Components

Declared in `manifest.yaml` `spec.components`; each has a `.yaml` (metadata) and a `.py`.

- `EventListener`: chat event hooks; enabled on the bot or route, not in a tool list.
- `Command`: `/command` handlers. `Tool`: functions a model can call.
- `Runner`: an agent runner or event processor.
- `KnowledgeEngine`, `KnowledgeRetriever`, `Parser`: knowledge base backends, retrieval, document parsing.
- `Page`: a page in the WebUI.
- `Webhook`: a public URL for pushes from outside systems; it needs no login, so `handle()` must verify
  the caller (token, or HMAC over `request.body`). Never open ports from a plugin.

## Rules that cause most broken plugins

- **Persistence**: nothing that must be kept goes to the filesystem (the plugin directory is replaced on
  upgrade and is not per Workspace). Use `set_plugin_storage` / `get_plugin_storage` (capability
  `storage.plugin`), `*_workspace_storage` for data shared between plugins, Runner state
  (`ctx.state_get` / `ctx.state_set`), and the vector APIs. Values are bytes, at most 10 MiB each.
- **Workspace operations**: `self.plugin.workspace.<domain>.<op>(...)` or
  `self.plugin.workspace.call("<op.id>", ...)` (Runners: `ctx.api.workspace`). They share ids with your
  own workspace operations; results are `{"ok": ..., "result" | "error"}`: check `ok`.
- **Permissions**: declare the minimum in `spec.permissions` (`workspace_operations`, `capabilities`);
  an empty declaration grants nothing, a missing one means legacy compatibility mode. The member
  confirms them after install.
- **Manifest**: root `README.md` in English; `metadata.label` / `description` in the supported locales.
