# Harness chat history

`ChatSession` uses the same `ChatHistory` interface on both shells. Web keeps the existing origin-local IndexedDB. Tauri stores chat records in `history/chat-history.sqlite3` under its app-local data directory. Like the previous IndexedDB history, SQLite history is plaintext at rest and is separate from the encrypted chat transport. Device keys, registry and session credentials are outside this database.

The v4.0 storage split is implemented with bundled SQLite (`rusqlite`) behind a local-main-window Tauri command rather than a generic SQL plugin so the renderer cannot supply SQL or choose a database file. The database includes the full `(instance, account, workspace, processor)` tuple on every key. Local scope isolation is not a replacement for Core authorization or OS filesystem permissions. The schema is created transactionally using `user_version`; an unknown version is rejected. Message writes and conversation recency updates are atomic.

On first desktop access to a scope, the app imports from its former WebView IndexedDB under the same app profile and origin. Each conversation and its messages commit together. A durable per-scope marker is written after all conversations succeed; interrupted imports retry, and existing SQLite conversations are not overwritten. The old records are never modified or deleted. The Web browser's external IndexedDB is not imported. A failed import or SQLite open fails chat initialization for that scope; reopening it retries.

After `pnpm build:web`, run `cargo test --release --locked` in `harness-client/src-tauri` for separate writer/reader process coverage and migration rollback/retry, and `cargo build --release --locked` on the target desktop OS for the packaged frontend and native dependency build.
