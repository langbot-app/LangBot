use rusqlite::{params, Connection, Transaction, TransactionBehavior};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{path::PathBuf, time::Duration};

pub struct HistoryPath(pub PathBuf);

#[derive(Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct Scope {
    instance_id: String,
    account_uuid: String,
    workspace_uuid: String,
    processor_uuid: String,
}

impl Scope {
    fn key(&self) -> Result<String> {
        let parts = [
            &self.instance_id,
            &self.account_uuid,
            &self.workspace_uuid,
            &self.processor_uuid,
        ];
        if parts.iter().any(|part| part.trim().is_empty()) {
            return Err("conversation_scope_invalid");
        }
        Ok(json!(parts).to_string())
    }
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", rename_all_fields = "camelCase")]
pub enum Request {
    List,
    Create {
        conversation: Value,
    },
    Messages {
        conversation_id: String,
    },
    Append {
        message: Value,
    },
    ImportNeeded,
    ImportConversation {
        conversation: Value,
        messages: Vec<Value>,
    },
    FinishImport,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Conversation {
    id: String,
    processor_kind: String,
    created_at: i64,
    updated_at: i64,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Message {
    id: String,
    conversation_id: String,
    role: String,
    created_at: i64,
    in_reply_to: Option<String>,
}

type Result<T> = std::result::Result<T, &'static str>;

fn db<T>(result: rusqlite::Result<T>) -> Result<T> {
    result.map_err(|_| "history_database_error")
}

#[tauri::command]
pub async fn chat_history(
    directory: tauri::State<'_, HistoryPath>,
    scope: Scope,
    request: Request,
) -> Result<Value> {
    let directory = directory.0.clone();
    tauri::async_runtime::spawn_blocking(move || execute(&mut open(&directory)?, &scope, request))
        .await
        .map_err(|_| "history_database_error")?
}

fn open(directory: &std::path::Path) -> Result<Connection> {
    let directory = directory.join("history");
    let mut builder = std::fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder
        .create(&directory)
        .map_err(|_| "history_database_error")?;
    // No renderer-supplied SQL, paths, or database names.
    let mut conn = db(Connection::open(directory.join("chat-history.sqlite3")))?;
    initialize(&mut conn)?;
    Ok(conn)
}

fn initialize(conn: &mut Connection) -> Result<()> {
    db(conn.busy_timeout(Duration::from_secs(5)))?;
    db(conn.pragma_update(None, "foreign_keys", true))?;
    let version: i64 = db(conn.pragma_query_value(None, "user_version", |row| row.get(0)))?;
    if version == 1 {
        return Ok(());
    }
    let tx = db(conn.transaction_with_behavior(TransactionBehavior::Immediate))?;
    match db(tx.pragma_query_value(None, "user_version", |row| row.get::<_, i64>(0)))? {
        0 => db(tx.execute_batch(include_str!("history-v1.sql")))?,
        1 => (),
        _ => return Err("history_schema_unsupported"),
    }
    db(tx.commit())
}

fn execute(conn: &mut Connection, scope: &Scope, request: Request) -> Result<Value> {
    let key = scope.key()?;
    match request {
        Request::List => {
            let mut stmt = db(conn.prepare(
                "SELECT payload, updated_at FROM conversations
                 WHERE scope = ?1 ORDER BY updated_at DESC, id",
            ))?;
            read_rows(&mut stmt, [&key], true)
        }
        Request::Messages { conversation_id } => {
            let mut stmt = db(conn.prepare(
                "SELECT payload FROM messages WHERE scope = ?1 AND conversation_id = ?2 ORDER BY created_at, id",
            ))?;
            read_rows(&mut stmt, [&key, &conversation_id], false)
        }
        Request::Create { conversation } => {
            let tx = db(conn.transaction_with_behavior(TransactionBehavior::Immediate))?;
            if !insert_conversation(&tx, scope, &key, &conversation)? {
                return Err("conversation_id_exists");
            }
            db(tx.commit())?;
            Ok(conversation)
        }
        Request::Append { message } => {
            let tx = db(conn.transaction_with_behavior(TransactionBehavior::Immediate))?;
            let inserted = append(&tx, scope, &key, &message)?;
            db(tx.commit())?;
            Ok(json!(inserted))
        }
        Request::ImportNeeded => Ok(json!(!imported(conn, &key)?)),
        Request::ImportConversation {
            conversation,
            messages,
        } => {
            let tx = db(conn.transaction_with_behavior(TransactionBehavior::Immediate))?;
            if !imported(&tx, &key)? && insert_conversation(&tx, scope, &key, &conversation)? {
                // IndexedDB sorts by timestamps, so parents need not precede replies.
                let id = conversation["id"].as_str().ok_or("conversation_invalid")?;
                for replies in [false, true] {
                    for message in &messages {
                        if message
                            .get("inReplyTo")
                            .is_some_and(|parent| !parent.is_null())
                            == replies
                        {
                            if message["conversationId"].as_str() != Some(id) {
                                return Err("conversation_id_mismatch");
                            }
                            append(&tx, scope, &key, message)?;
                        }
                    }
                }
            }
            db(tx.commit())?;
            Ok(Value::Null)
        }
        Request::FinishImport => {
            db(conn.execute(
                "INSERT INTO indexeddb_imports VALUES (?1) ON CONFLICT DO NOTHING",
                [&key],
            ))?;
            Ok(Value::Null)
        }
    }
}

fn imported(conn: &Connection, key: &str) -> Result<bool> {
    db(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM indexeddb_imports WHERE scope = ?1)",
        [key],
        |row| row.get(0),
    ))
}

fn read_rows(
    stmt: &mut rusqlite::Statement<'_>,
    params: impl rusqlite::Params,
    conversation: bool,
) -> Result<Value> {
    let mut rows = db(stmt.query(params))?;
    let mut values = Vec::new();
    while let Some(row) = db(rows.next())? {
        let payload: String = db(row.get(0))?;
        let mut value: Value =
            serde_json::from_str(&payload).map_err(|_| "history_database_error")?;
        if conversation {
            value
                .as_object_mut()
                .ok_or("history_database_error")?
                .insert("updatedAt".into(), json!(db(row.get::<_, i64>(1))?));
        }
        values.push(value);
    }
    Ok(Value::Array(values))
}

fn verify_scope(scope: &Scope, value: &Value) -> Result<()> {
    if Scope::deserialize(value).map_err(|_| "conversation_scope_invalid")? != *scope {
        return Err("conversation_scope_mismatch");
    }
    Ok(())
}

fn insert_conversation(
    tx: &Transaction<'_>,
    scope: &Scope,
    key: &str,
    value: &Value,
) -> Result<bool> {
    verify_scope(scope, value)?;
    let row = Conversation::deserialize(value).map_err(|_| "conversation_invalid")?;
    if row.id.is_empty() || !matches!(row.processor_kind.as_str(), "agent" | "pipeline") {
        return Err("conversation_invalid");
    }
    Ok(db(tx.execute(
        "INSERT INTO conversations VALUES (?1, ?2, ?3, ?4) ON CONFLICT (scope, id) DO NOTHING",
        params![
            key,
            row.id,
            row.updated_at.max(row.created_at),
            value.to_string()
        ],
    ))? == 1)
}

fn append(tx: &Transaction<'_>, scope: &Scope, key: &str, value: &Value) -> Result<bool> {
    verify_scope(scope, value)?;
    let row = Message::deserialize(value).map_err(|_| "message_invalid")?;
    let exists: bool = db(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM conversations WHERE scope = ?1 AND id = ?2)",
        params![key, row.conversation_id],
        |r| r.get(0),
    ))?;
    if !exists {
        return Err("conversation_not_found");
    }
    let duplicate: bool = db(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM messages WHERE scope = ?1 AND conversation_id = ?2 AND id = ?3)",
        params![key, row.conversation_id, row.id], |r| r.get(0),
    ))?;
    if duplicate {
        return Ok(false);
    }
    if let Some(parent) = row.in_reply_to {
        let exists: bool = db(tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM messages WHERE scope = ?1 AND conversation_id = ?2 AND id = ?3 AND role = 'user')",
            params![key, row.conversation_id, parent], |r| r.get(0),
        ))?;
        if !exists {
            return Err("reply_origin_not_found");
        }
    }
    db(tx.execute(
        "INSERT INTO messages VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
        params![
            key,
            row.conversation_id,
            row.id,
            row.role,
            row.created_at,
            value.to_string()
        ],
    ))?;
    db(tx.execute(
        "UPDATE conversations SET updated_at = max(updated_at, ?3) WHERE scope = ?1 AND id = ?2",
        params![key, row.conversation_id, row.created_at],
    ))?;
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{env, path::Path, process::Command};

    fn scopes() -> Vec<Value> {
        let base =
            json!({"instanceId":"i","accountUuid":"a","workspaceUuid":"w","processorUuid":"p"});
        let mut result = vec![base.clone()];
        for field in [
            "instanceId",
            "accountUuid",
            "workspaceUuid",
            "processorUuid",
        ] {
            let mut other = base.clone();
            other[field] = json!("other");
            result.push(other);
        }
        result
    }

    fn record(scope: &Value, extra: Value) -> Value {
        let mut row = scope.as_object().unwrap().clone();
        row.extend(extra.as_object().unwrap().clone());
        Value::Object(row)
    }

    fn conversation(scope: &Value, id: &str, time: i64) -> Value {
        record(
            scope,
            json!({"id":id,"processorKind":"agent","createdAt":time,"updatedAt":time}),
        )
    }

    fn user(scope: &Value, text: String) -> Value {
        record(
            scope,
            json!({"id":"turn","conversationId":"chat","role":"user","createdAt":4,
            "content":{"text":text,"attachments":[{"name":"file.txt","size":3,"mimeType":"text/plain","dataUrl":"data:text/plain;base64,YWJj"}]}}),
        )
    }

    fn send(conn: &mut Connection, scope: &Value, request: Value) -> Result<Value> {
        execute(
            conn,
            &Scope::deserialize(scope).unwrap(),
            Request::deserialize(&request).unwrap(),
        )
    }

    #[test]
    #[ignore = "launched as an isolated subprocess by the persistence test"]
    fn restart_child() {
        let directory = env::var_os("HARNESS_TEST_HISTORY_RESTART").unwrap();
        let mut conn = open(Path::new(&directory)).unwrap();
        let scopes = scopes();
        if env::var("HARNESS_TEST_HISTORY_MODE").unwrap() == "write" {
            for (index, scope) in scopes.iter().enumerate() {
                assert_eq!(send(&mut conn, scope, json!({"op":"list"})), Ok(json!([])));
                assert_eq!(
                    send(
                        &mut conn,
                        scope,
                        json!({"op":"messages","conversationId":"chat"})
                    ),
                    Ok(json!([]))
                );
                if index != 0 {
                    assert_eq!(
                        send(
                            &mut conn,
                            scope,
                            json!({"op":"append","message":user(&scopes[0], "wrong".into())})
                        ),
                        Err("conversation_scope_mismatch")
                    );
                    assert_eq!(
                        send(
                            &mut conn,
                            scope,
                            json!({"op":"append","message":user(scope, "missing".into())})
                        ),
                        Err("conversation_not_found")
                    );
                }
                send(
                    &mut conn,
                    scope,
                    json!({"op":"create","conversation":conversation(scope,"chat",1)}),
                )
                .unwrap();
                let request =
                    json!({"op":"append","message":user(scope, format!("scope {index}"))});
                assert_eq!(send(&mut conn, scope, request.clone()), Ok(json!(true)));
                assert_eq!(send(&mut conn, scope, request), Ok(json!(false)));
            }
        } else {
            for (index, scope) in scopes.iter().enumerate() {
                let rows = send(&mut conn, scope, json!({"op":"list"})).unwrap();
                assert_eq!(
                    rows,
                    json!([record(
                        &conversation(scope, "chat", 1),
                        json!({"updatedAt":4})
                    )])
                );
                let rows = send(
                    &mut conn,
                    scope,
                    json!({"op":"messages","conversationId":"chat"}),
                )
                .unwrap();
                assert_eq!(rows, json!([user(scope, format!("scope {index}"))]));
            }
        }
    }

    #[test]
    fn persistent_history_isolated_on_each_scope_axis_after_process_exit() {
        let dir = tempfile::tempdir().unwrap();
        for mode in ["write", "read"] {
            let output = Command::new(env::current_exe().unwrap())
                .args(["--ignored", "--exact", "history::tests::restart_child"])
                .env("HARNESS_TEST_HISTORY_RESTART", dir.path())
                .env("HARNESS_TEST_HISTORY_MODE", mode)
                .output()
                .unwrap();
            assert!(
                output.status.success()
                    && String::from_utf8_lossy(&output.stdout).contains("1 passed"),
                "{mode} subprocess: {} {}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
        }
    }

    #[test]
    fn legacy_import_rolls_back_bad_conversation_and_retries_without_overwrite() {
        let dir = tempfile::tempdir().unwrap();
        let scope = &scopes()[0];
        let other = &scopes()[1];
        let mut conn = open(dir.path()).unwrap();
        let old = conversation(scope, "chat", 1);
        let parent = user(scope, "legacy".into());
        let reply = record(
            scope,
            json!({"id":"reply","conversationId":"chat","role":"assistant","createdAt":3,
            "content":"hello","inReplyTo":"turn","final":true,"execution":{"source":"agent","id":"execution"}}),
        );
        let migrate = |messages: Value| json!({"op":"import_conversation","conversation":old,"messages":messages});
        assert_eq!(
            send(&mut conn, scope, json!({"op":"import_needed"})),
            Ok(json!(true))
        );
        assert_eq!(
            send(&mut conn, scope, migrate(json!([reply]))),
            Err("reply_origin_not_found")
        );
        assert_eq!(send(&mut conn, scope, json!({"op":"list"})), Ok(json!([])));
        send(&mut conn, scope, migrate(json!([reply, parent]))).unwrap();
        drop(conn); // Simulate interruption before recording completion for this scope.
        let mut conn = open(dir.path()).unwrap();
        send(
            &mut conn,
            scope,
            migrate(json!([user(scope, "don't replace".into())])),
        )
        .unwrap();
        send(&mut conn, scope, json!({"op":"finish_import"})).unwrap();
        assert_eq!(
            send(&mut conn, scope, json!({"op":"import_needed"})),
            Ok(json!(false))
        );
        assert_eq!(
            send(&mut conn, other, json!({"op":"import_needed"})),
            Ok(json!(true))
        );
        assert_eq!(
            send(
                &mut conn,
                scope,
                json!({"op":"messages","conversationId":"chat"})
            ),
            Ok(json!([reply, parent]))
        );
        send(
            &mut conn,
            scope,
            json!({"op":"create","conversation":conversation(scope,"new",2)}),
        )
        .unwrap();
        assert_eq!(
            send(&mut conn, scope, json!({"op":"list"})).unwrap()[0]["id"],
            "chat"
        );
    }
}
