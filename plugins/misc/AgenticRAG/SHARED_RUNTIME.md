# Shared runtime source candidate (SDK >=0.7.4)

This source declares `sharedRuntime: shared-runtime-v1` and `componentModel: stateless-v1`.
It is source-reviewed for the multi-tenant contract; it is **not certified** and makes no
claim of live tenant acceptance.

- Configuration is read per invocation with `self.get_config()`. AgenticRAG declares no
  config items (`spec.config: []`); nothing from an installation is copied onto the
  plugin, the components or module globals.
- `initialize()` is empty, so a shared worker is never initialized with another
  installation's settings. No SDK process-global settings are modified.

## Per invocation

- `QueryKnowledge.call` builds a new `QueryBasedAPIProxy(query_id=<call argument>,
  plugin_runtime_handler=self.plugin.plugin_runtime_handler)` for every tool call
  (`components/tools/query_knowledge.py`); nothing is cached on the shared tool object, so
  concurrent invocations cannot observe each other's query id.
- `DisableNaiveRAG` reads the per-event Host signal `_host_query_knowledge_available`.
  Only an explicit `True` with selected knowledge bases sets
  `_skip_automatic_knowledge_retrieval` and adds the system prompt. The listener
  preserves `_knowledge_base_uuids` for explicit tool calls. Earlier Hosts without
  this signal keep automatic retrieval enabled.
- Retrieval authority comes from the task-local SDK invocation; the tool passes the
  runtime handler through to the proxy rather than holding an API client.

## Identity

No upstream/tenant identity is derived: knowledge-base access is scoped by the Host's
query-based API, not by a plugin-computed identity.

## Tests

`tests/test_shared_runtime.py` drives one plugin/component object graph across two
distinct `InstallationBinding` values with the real SDK `bind_invocation(...)` and
`InstallationBinding`, and asserts (a) each call constructs a fresh proxy carrying that
call's query id and the shared runtime handler, and (b) the listener's naive-RAG decision
follows the invocation's tool availability and only touches the per-event context.
The tests simulate knowledge-base replies and Host signals.

## Known limits

- `spec.config` is empty: the plugin exposes no installation settings.
- Core determines which tools are available to the current model and pipeline.
- No claim of certification; independent review and two-Workspace invocation acceptance
  are still required.
