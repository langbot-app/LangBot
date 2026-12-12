//! Signs the LangBot window in with the user's LangBot Account.
//!
//! Space OAuth runs in the system browser (where the user is signed in and
//! third-party providers work). Core keeps the result as a one-time handoff
//! that only this launcher can collect, using a private key it writes to the
//! instance's data dir. The window then redeems a 60 s code for the same
//! Account session. Contract: LangBot `dev-docs/API_KEY_AUTH.md`
//! ("Desktop account sessions").
//!
//! Every failure falls back to opening the plain WebUI, so older Cores and
//! local-password instances keep working.

use std::io::Read;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use serde_json::Value;
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_opener::OpenerExt;

use crate::instance;

const KEY_FILE: &str = "desktop-launcher.key";
const SESSION_FILE: &str = "account-session.json";
const HEADER: &str = "X-LangBot-Launcher";
const POLL_EVERY: Duration = Duration::from_millis(1500);

/// A sign-in is waiting for the browser; a second request must not start
/// another one.
static LOGIN_RUNNING: AtomicBool = AtomicBool::new(false);
static LOGIN_CANCELLED: AtomicBool = AtomicBool::new(false);

pub fn cancel_login() {
    LOGIN_CANCELLED.store(true, Ordering::SeqCst);
}

/// `desktop-launcher.key` under the instance data dir (Core reads it through
/// `LANGBOT_DATA_ROOT`, which lbctl points at `<instance>/data`).
fn key_path() -> PathBuf {
    instance::dir().join("data").join(KEY_FILE)
}

fn random_hex(bytes: usize) -> Result<String, String> {
    let mut buf = vec![0u8; bytes];
    getrandom::getrandom(&mut buf).map_err(|e| e.to_string())?;
    Ok(buf.iter().map(|b| format!("{b:02x}")).collect())
}

fn write_private(path: &PathBuf, contents: &[u8]) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    let tmp = path.with_extension("tmp");
    std::fs::write(&tmp, contents).map_err(|e| e.to_string())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600)).map_err(|e| e.to_string())?;
    }
    std::fs::rename(&tmp, path).map_err(|e| e.to_string())
}

/// Reads the launcher key, creating it on first use.
pub fn ensure_key() -> Result<String, String> {
    let path = key_path();
    if let Ok(text) = std::fs::read_to_string(&path) {
        let text = text.trim().to_string();
        if text.len() >= 32 {
            return Ok(text);
        }
    }
    let key = random_hex(32)?;
    write_private(&path, key.as_bytes())?;
    Ok(key)
}

fn session_path(app: &AppHandle) -> Option<PathBuf> {
    app.path().app_config_dir().ok().map(|dir| dir.join(SESSION_FILE))
}

fn stored_token(app: &AppHandle) -> Option<String> {
    let text = std::fs::read_to_string(session_path(app)?).ok()?;
    let value: Value = serde_json::from_str(&text).ok()?;
    value.get("token")?.as_str().map(String::from)
}

fn store_token(app: &AppHandle, token: Option<&str>) {
    let Some(path) = session_path(app) else { return };
    match token {
        Some(token) => {
            let _ = write_private(&path, serde_json::json!({ "token": token }).to_string().as_bytes());
        }
        None => {
            let _ = std::fs::remove_file(path);
        }
    }
}

/// HTTP status and JSON body of a Core API call (`None` if unreachable).
fn request(method: &str, url: &str, key: &str, bearer: Option<&str>, body: Option<Value>) -> Option<(u16, Value)> {
    let agent = ureq::AgentBuilder::new().timeout(Duration::from_secs(15)).build();
    let mut req = agent.request(method, url).set(HEADER, key);
    if let Some(token) = bearer {
        req = req.set("Authorization", &format!("Bearer {token}"));
    }
    let result = match body {
        Some(body) => req.send_json(body),
        None => req.call(),
    };
    let response = match result {
        Ok(response) => response,
        Err(ureq::Error::Status(_, response)) => response,
        Err(_) => return None,
    };
    let status = response.status();
    let mut text = String::new();
    let _ = response.into_reader().take(1 << 20).read_to_string(&mut text);
    Some((status, serde_json::from_str(&text).unwrap_or(Value::Null)))
}

enum WindowCode {
    Url(String),
    /// The stored session expired or was revoked.
    SignInAgain,
    /// This Core has no Desktop sessions (older release, or no key file).
    Unsupported,
}

fn window_code(endpoint: &str, key: &str, token: &str) -> WindowCode {
    match request("POST", &format!("{endpoint}/api/v1/user/launcher-session"), key, Some(token), None) {
        Some((200, body)) if body["code"] == 0 => match body["data"]["code"].as_str() {
            Some(code) => WindowCode::Url(format!("{endpoint}/auth/launcher?code={code}")),
            None => WindowCode::Unsupported,
        },
        Some((401, _)) => WindowCode::SignInAgain,
        _ => WindowCode::Unsupported,
    }
}

fn emit(app: &AppHandle, phase: &str, error: Option<String>) {
    let _ = app.emit("desktop-login", serde_json::json!({ "phase": phase, "error": error }));
}

/// Space sign-in in the system browser; returns the Account token.
fn sign_in(app: &AppHandle, endpoint: &str, key: &str) -> Result<Option<String>, String> {
    let redirect = format!("{endpoint}/auth/space/callback");
    let query = format!("redirect_uri={}&handoff=1", urlencode(&redirect));
    let Some((200, body)) = request("GET", &format!("{endpoint}/api/v1/user/space/authorize-url?{query}"), key, None, None) else {
        return Ok(None);
    };
    let (Some(authorize_url), Some(id), Some(secret)) = (
        body["data"]["authorize_url"].as_str(),
        body["data"]["handoff"]["id"].as_str(),
        body["data"]["handoff"]["secret"].as_str(),
    ) else {
        // No handoff in the reply: this Core predates Desktop sign-in.
        return Ok(None);
    };
    let expires = Duration::from_secs(body["data"]["handoff"]["expires_in"].as_u64().unwrap_or(600));
    app.opener().open_url(authorize_url, None::<&str>).map_err(|e| e.to_string())?;
    emit(app, "waiting", None);
    let started = Instant::now();
    let poll_body = serde_json::json!({ "id": id, "secret": secret });
    while started.elapsed() < expires {
        std::thread::sleep(POLL_EVERY);
        if LOGIN_CANCELLED.load(Ordering::SeqCst) {
            return Err("cancelled".into());
        }
        let url = format!("{endpoint}/api/v1/user/space/handoff/poll");
        match request("POST", &url, key, None, Some(poll_body.clone())) {
            Some((200, body)) => match body["data"]["status"].as_str() {
                Some("completed") => {
                    return body["data"]["result"]["token"]
                        .as_str()
                        .map(|t| Some(t.to_string()))
                        .ok_or_else(|| "sign-in returned no session".to_string());
                }
                Some("failed") => {
                    let error = &body["data"]["error"];
                    return Err(error["msg"].as_str().or(error["code"].as_str()).unwrap_or("sign-in failed").to_string());
                }
                _ => {}
            },
            // Throttled or Core briefly unreachable: keep waiting.
            Some((429, _)) | None => {}
            Some((404, _)) => return Err("sign-in expired; please try again".into()),
            Some((status, _)) => return Err(format!("unexpected response {status}")),
        }
    }
    Err("sign-in timed out; please try again".into())
}

fn urlencode(value: &str) -> String {
    value
        .bytes()
        .map(|b| match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => (b as char).to_string(),
            _ => format!("%{b:02X}"),
        })
        .collect()
}

/// The URL the LangBot window should open: a signed-in `/auth/launcher` URL
/// when possible, else the plain WebUI. `fresh` skips the stored session
/// (the user asked to sign in from inside the window). Blocking: run it off
/// the event loop.
pub fn window_url(app: &AppHandle, endpoint: &str, fresh: bool) -> String {
    let endpoint = endpoint.trim_end_matches('/').to_string();
    let Ok(key) = ensure_key() else { return endpoint };
    if !fresh {
        if let Some(token) = stored_token(app) {
            match window_code(&endpoint, &key, &token) {
                WindowCode::Url(url) => return url,
                WindowCode::Unsupported => return endpoint,
                WindowCode::SignInAgain => store_token(app, None),
            }
        }
    }
    if LOGIN_RUNNING.swap(true, Ordering::SeqCst) {
        return endpoint;
    }
    LOGIN_CANCELLED.store(false, Ordering::SeqCst);
    let result = sign_in(app, &endpoint, &key);
    LOGIN_RUNNING.store(false, Ordering::SeqCst);
    match result {
        Ok(Some(token)) => {
            store_token(app, Some(&token));
            emit(app, "done", None);
            match window_code(&endpoint, &key, &token) {
                WindowCode::Url(url) => url,
                _ => endpoint,
            }
        }
        Ok(None) => endpoint,
        Err(message) => {
            emit(app, if message == "cancelled" { "cancelled" } else { "failed" }, Some(message));
            endpoint
        }
    }
}

/// True for a LangBot Account (Space) sign-in started inside the window: an
/// OAuth URL whose `redirect_uri` is this LangBot's login callback. Binding
/// (`?mode=bind`) is not intercepted.
pub fn is_window_sign_in(target: &tauri::Url, local: &tauri::Url) -> bool {
    target.query_pairs().any(|(name, value)| {
        name == "redirect_uri"
            && tauri::Url::parse(&value)
                .is_ok_and(|r| r.origin() == local.origin() && r.path() == "/auth/space/callback" && r.query().is_none())
    })
}

pub fn running() -> bool {
    LOGIN_RUNNING.load(Ordering::SeqCst)
}
