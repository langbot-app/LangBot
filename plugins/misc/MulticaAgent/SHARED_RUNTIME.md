# Shared runtime

MulticaAgent declares `shared-runtime-v1` and `stateless-v1`. The Runner keeps its state in the conversation state of the current run. The EventListener reads configuration and credentials only inside event invocations.

Process-local caches (workspace issue prefix, issue cooldown per group) are keyed by `instance_uuid:workspace_uuid:installation_uuid` and dropped in `on_installation_revoked`. They hold no credentials or issue content and may be lost at any time: the prefix is fetched again and a cooldown starts over. No background tasks are created.
