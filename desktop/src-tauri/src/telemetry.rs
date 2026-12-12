//! Anonymous launcher usage telemetry (`desktop_event`, Space contract in
//! LANG-987). One record per launcher action: what happened, whether it
//! worked, how long it took, and a few environment facts. No chat content,
//! no config values, no paths.
//!
//! Disabled by the settings toggle or `LANGBOT_TELEMETRY=0|false|off`.
//! Sending never blocks or fails a user action.

use std::path::PathBuf;
use std::sync::OnceLock;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value as Json};
use tauri::{AppHandle, Manager};

use crate::instance;

const DEFAULT_ENDPOINT: &str = "https://space.langbot.app/api/v1/telemetry";
const MAX_ERROR_CHARS: usize = 2000;

#[derive(Default, Serialize, Deserialize)]
struct TelemetryState {
    #[serde(default)]
    instance_id: String,
    /// User opt-out from the settings page.
    #[serde(default)]
    disabled: bool,
}

static LBCTL_VERSION: OnceLock<String> = OnceLock::new();

fn state_file(app: &AppHandle) -> Option<PathBuf> {
    app.path().app_config_dir().ok().map(|dir| dir.join("telemetry.json"))
}

fn load(app: &AppHandle) -> TelemetryState {
    state_file(app)
        .and_then(|path| std::fs::read_to_string(path).ok())
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or_default()
}

fn store(app: &AppHandle, state: &TelemetryState) {
    if let Some(path) = state_file(app) {
        if let Some(parent) = path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        if let Ok(text) = serde_json::to_string_pretty(state) {
            let _ = std::fs::write(path, text);
        }
    }
}

fn env_disabled() -> bool {
    std::env::var("LANGBOT_TELEMETRY")
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "0" | "false" | "off" | "no"))
        .unwrap_or(false)
}

pub fn enabled(app: &AppHandle) -> bool {
    !env_disabled() && !load(app).disabled
}

pub fn set_enabled(app: &AppHandle, on: bool) {
    let mut state = load(app);
    state.disabled = !on;
    store(app, &state);
}

/// Stable anonymous id of this Desktop install, created on first use.
fn instance_id(app: &AppHandle) -> String {
    let mut state = load(app);
    if uuid_like(&state.instance_id) {
        return state.instance_id;
    }
    state.instance_id = new_uuid();
    store(app, &state);
    state.instance_id
}

/// Remembers the bundled lbctl version, reported with every record.
pub fn set_lbctl_version(version: &str) {
    let _ = LBCTL_VERSION.set(version.to_string());
}

/// Random UUID v4 from the OS RNG (via std's hasher seeding) and time; no
/// extra crates. Uniqueness, not secrecy, is what matters here.
fn new_uuid() -> String {
    use std::collections::hash_map::RandomState;
    use std::hash::{BuildHasher, Hasher};
    let mut bytes = [0u8; 16];
    for chunk in bytes.chunks_mut(8) {
        let mut hasher = RandomState::new().build_hasher();
        hasher.write_u128(
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0),
        );
        chunk.copy_from_slice(&hasher.finish().to_le_bytes()[..chunk.len()]);
    }
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    let hex: String = bytes.iter().map(|b| format!("{b:02x}")).collect();
    format!("{}-{}-{}-{}-{}", &hex[0..8], &hex[8..12], &hex[12..16], &hex[16..20], &hex[20..32])
}

fn uuid_like(value: &str) -> bool {
    let parts: Vec<&str> = value.split('-').collect();
    parts.len() == 5
        && [8, 4, 4, 4, 12].iter().zip(&parts).all(|(len, part)| part.len() == *len)
        && value.chars().all(|c| c == '-' || c.is_ascii_hexdigit())
        && value == value.to_ascii_lowercase()
}

fn os_name() -> &'static str {
    match std::env::consts::OS {
        "macos" => "macos",
        "windows" => "windows",
        "linux" => "linux",
        _ => "other",
    }
}

fn locale() -> String {
    for key in ["LC_ALL", "LC_MESSAGES", "LANG"] {
        if let Ok(value) = std::env::var(key) {
            let value = value.split('.').next().unwrap_or("").replace('_', "-");
            if !value.is_empty() && value != "C" && value != "POSIX" {
                return value;
            }
        }
    }
    if instance::prefers_chinese() { "zh".into() } else { String::new() }
}

/// Strips the user's home directory (and with it the user name) from error
/// text before it leaves the machine, and bounds its size.
pub fn scrub(text: &str) -> String {
    let mut out = text.to_string();
    if let Some(home) = dirs::home_dir() {
        let home = home.to_string_lossy().to_string();
        if home.len() > 1 {
            out = out.replace(&home, "~");
            out = out.replace(&home.replace('\\', "/"), "~");
        }
    }
    if out.chars().count() > MAX_ERROR_CHARS {
        out = out.chars().take(MAX_ERROR_CHARS).collect();
    }
    out
}

/// One launcher event.
pub struct Event<'a> {
    pub operation: &'a str,
    pub outcome: &'a str,
    pub duration_ms: u64,
    pub error: Option<&'a str>,
    pub features: Map<String, Json>,
}

impl<'a> Event<'a> {
    pub fn ok(operation: &'a str) -> Self {
        Event { operation, outcome: "ok", duration_ms: 0, error: None, features: Map::new() }
    }

    pub fn with(mut self, key: &str, value: impl Into<Json>) -> Self {
        self.features.insert(key.to_string(), value.into());
        self
    }
}

fn payload(app: &AppHandle, event: &Event) -> Json {
    let mut features = Map::new();
    features.insert("os".into(), os_name().into());
    features.insert("arch".into(), std::env::consts::ARCH.into());
    features.insert("locale".into(), locale().into());
    features.insert(
        "core_version".into(),
        instance::read_record(&instance::dir()).map(|r| r.core_version).unwrap_or_default().into(),
    );
    features.insert("lbctl_version".into(), LBCTL_VERSION.get().cloned().unwrap_or_default().into());
    for (key, value) in &event.features {
        features.insert(key.clone(), value.clone());
    }
    json!({
        "event_type": "desktop_event",
        "schema": 1,
        "event_id": new_uuid(),
        "instance_id": instance_id(app),
        "version": app.package_info().version.to_string(),
        "operation": event.operation,
        "outcome": event.outcome,
        "duration_ms": event.duration_ms,
        "error": event.error.map(scrub).unwrap_or_default(),
        "timestamp": now_rfc3339(),
        "features": features,
    })
}

fn now_rfc3339() -> String {
    // Seconds precision is enough; Space stamps records on receipt anyway.
    let secs = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
    let (days, rem) = (secs / 86_400, secs % 86_400);
    let (y, m, d) = civil_from_days(days as i64);
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z", rem / 3600, rem % 3600 / 60, rem % 60)
}

/// Days since 1970-01-01 to (year, month, day), proleptic Gregorian.
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (yoe + era * 400 + i64::from(m <= 2), m, d)
}

/// Sends one record in the background. Errors are swallowed.
pub fn send(app: &AppHandle, event: Event) {
    if !enabled(app) {
        return;
    }
    let body = payload(app, &event);
    let endpoint = std::env::var("LANGBOT_DESKTOP_TELEMETRY_URL").unwrap_or_else(|_| DEFAULT_ENDPOINT.to_string());
    std::thread::spawn(move || {
        let agent = ureq::AgentBuilder::new().timeout(Duration::from_secs(8)).build();
        let _ = agent
            .post(&endpoint)
            .set("User-Agent", concat!("langbot-desktop/", env!("CARGO_PKG_VERSION")))
            .send_json(body);
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn uuids_are_v4_and_unique() {
        let a = new_uuid();
        let b = new_uuid();
        assert!(uuid_like(&a), "{a}");
        assert_ne!(a, b);
        assert_eq!(&a[14..15], "4");
        assert!(matches!(&a[19..20], "8" | "9" | "a" | "b"));
        assert!(!uuid_like("not-a-uuid"));
        assert!(!uuid_like("8A0F0000-0000-4000-8000-000000000000"));
    }

    #[test]
    fn scrub_removes_home_and_bounds_length() {
        let home = dirs::home_dir().unwrap().to_string_lossy().to_string();
        let text = format!("failed to open {home}/secret/file");
        assert_eq!(scrub(&text), "failed to open ~/secret/file");
        assert_eq!(scrub(&"x".repeat(5000)).chars().count(), MAX_ERROR_CHARS);
    }

    #[test]
    fn rfc3339_dates() {
        assert_eq!(civil_from_days(0), (1970, 1, 1));
        assert_eq!(civil_from_days(20_433), (2025, 12, 11));
        assert_eq!(civil_from_days(11_016), (2000, 2, 29));
        let now = now_rfc3339();
        assert_eq!(now.len(), 20);
        assert!(now.ends_with('Z'));
    }
}
