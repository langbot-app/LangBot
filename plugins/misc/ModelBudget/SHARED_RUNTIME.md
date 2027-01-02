# Shared runtime source candidate (SDK >=0.7.4)

This source declares `sharedRuntime: shared-runtime-v1` and `componentModel: stateless-v1`. It is not certified.

- **Per invocation:** the price source is read from the current installation's config on every command. The command object stores nothing.
- **Process-wide:** public price lists, cached per source for five minutes. They hold no tenant data and do not depend on the installation, so they are not keyed by binding and `on_installation_revoked` has nothing to release.
- **Event loop:** downloads use an async client with a 10-second timeout. Each source has its own lock, so overlapping commands share one download.
- **Known limit:** while a source is down, each command waits for its own attempt.
