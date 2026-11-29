CREATE TABLE conversations (
    scope TEXT NOT NULL,
    id TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (scope, id)
);
CREATE INDEX conversations_recency ON conversations (scope, updated_at DESC, id);

CREATE TABLE messages (
    scope TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    created_at INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (scope, conversation_id, id),
    FOREIGN KEY (scope, conversation_id) REFERENCES conversations (scope, id)
);
CREATE INDEX messages_chronology ON messages (scope, conversation_id, created_at, id);

CREATE TABLE indexeddb_imports (scope TEXT NOT NULL PRIMARY KEY);
PRAGMA user_version = 1;
