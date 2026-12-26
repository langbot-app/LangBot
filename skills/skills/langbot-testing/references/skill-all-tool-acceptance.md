# Skill discovery and delivery checks

Use the [lbctl setup guide](../../../../docs/en/deploy/lbctl.mdx) to connect an approved harness.
Set `LANGBOT_LBCTL_RUNNER_ID` to the full `runtime:<node>/<harness>` value in the
test Workspace. Identify its saved Chat with `LANGBOT_LBCTL_PIPELINE_URL` or
`LANGBOT_LBCTL_PIPELINE_NAME`. Keep the local policy and Workspace credential
on the execution machine. Never copy either into a prompt or test evidence.

## Browser cases

| Case | Evidence to compare |
| --- | --- |
| `lbctl-runtime-debug-chat` | Match the saved Runner ID, two Debug Chat replies and the run-scoped resource and history requests. |
| `lbctl-runtime-skill-discovery` | Match `lbctl run skill list` against the selected skills, then use `lbctl run skill read qa-runtime-discovery` to recover the marker from its instructions. Confirm the excluded QA skill is absent. |
| `sandbox-skill-authoring-e2e` | Check LocalAgent creation, registration, activation and execution from the mounted skill. Use the [sandbox procedure](sandbox-skill-authoring.md) to verify the actual backend. |
| `mcp-stdio-tool-call` | Check the independent MCP fixture on LocalAgent. Third-party plugins can still use the SDK MCP bridge and its run-scoped permissions. |

Use `bin/lbs test plan <case-id>` before the browser run. Record the exact
Runner, Chat, run ID and redacted request outcomes. A visible marker alone
does not establish which operation supplied it. Mark missing runtime
registration or fixture access as blocked. Keep execution evidence separate
for each harness and sandbox backend.

## Shared contracts

- Verify that skill visibility follows the selected resources and Workspace.
  LocalAgent receives the authorized tool schemas, including prefilled
  parameters and the fallback detail lookup when needed.
- Verify activation persistence separately in the same conversation. For an
  SDK MCP consumer, check `langbot_list_assets` and `langbot_activate_skill`
  against the granted skill set.
- For a local harness check the materialized skill revision before and after an
  update. Never infer successful execution or activation from a cached listing.
