# Shared runtime placement (`shared-runtime-v1` + `stateless-v1`)

One `XmasHat` object and one `XmasHatListener` serve every installation of
the artifact digest.

- **Config**: every value (key, model, prompt, triggers, texts) is read through
  `self.plugin.get_config()` on each invocation. Nothing from config is
  stored on the shared object, and `initialize()` does no tenant work.
- **Group switches**: kept in plugin storage (`always_group:<bot_uuid>:<group_id>`).
  Plugin storage is scoped to the installation by the Host.
- **Process-wide guards**: the per-user cooldown and in-flight sets are keyed by
  `<bot_uuid>:<sender_id>`. Bot UUIDs are unique per Workspace, so one
  installation never throttles another. The generation semaphore is shared
  by the whole worker process and only bounds concurrent upstream calls.
- **Network**: one `httpx.AsyncClient` is created and closed per invocation.
