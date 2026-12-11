//! Where the desktop instance lives and how to read its state without
//! spawning lbctl. Paths mirror lbctl `deploy.Home()` / `deploy.InstanceDir()`.

use std::io::{Read, Seek, SeekFrom, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde::Deserialize;

/// lbctl instance name used by the desktop app. A separate name keeps it
/// apart from any `default` instance the user installed with lbctl directly.
pub const INSTANCE_NAME: &str = "desktop";

#[derive(Debug, Clone, Deserialize)]
pub struct Record {
    pub port: u16,
    pub endpoint: String,
    pub core_version: String,
    #[serde(default)]
    pub uninstalled: bool,
}

/// lbctl home: `LANGBOT_HOME`, else `%LOCALAPPDATA%\LangBot` on Windows,
/// else `~/.langbot`.
pub fn home() -> PathBuf {
    if let Some(value) = std::env::var_os("LANGBOT_HOME").filter(|v| !v.is_empty()) {
        let path = PathBuf::from(value);
        return std::path::absolute(&path).unwrap_or(path);
    }
    if cfg!(windows) {
        return dirs::cache_dir().unwrap_or_else(std::env::temp_dir).join("LangBot");
    }
    dirs::home_dir().unwrap_or_else(std::env::temp_dir).join(".langbot")
}

pub fn dir() -> PathBuf {
    home().join("instances").join(INSTANCE_NAME)
}

/// Reads `deployment.yaml`. Returns None when the instance is not installed
/// (or was uninstalled), which the UI shows as "not installed".
pub fn read_record(dir: &Path) -> Option<Record> {
    if !dir.join(".lbctl-managed").is_file() {
        return None;
    }
    let text = std::fs::read_to_string(dir.join("deployment.yaml")).ok()?;
    let record: Record = serde_yaml::from_str(&text).ok()?;
    (!record.uninstalled).then_some(record)
}

/// Marker that a Desktop-driven install started but has not finished. It sits
/// next to the instance dir (lbctl owns the dir itself). An interrupted or
/// failed install leaves `deployment.yaml` behind, but the instance cannot
/// start, so the app must offer "Install" again rather than "Start".
fn install_pending_marker(dir: &Path) -> PathBuf {
    let name = dir.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    dir.with_file_name(format!("{name}.install-pending"))
}

pub fn install_pending(dir: &Path) -> bool {
    install_pending_marker(dir).exists()
}

pub fn set_install_pending(dir: &Path, pending: bool) {
    let marker = install_pending_marker(dir);
    if pending {
        if let Some(parent) = marker.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let _ = std::fs::write(marker, b"");
    } else {
        let _ = std::fs::remove_file(marker);
    }
}

/// The record of a fully installed instance; None while an install is
/// pending or after it was interrupted.
pub fn read_installed(dir: &Path) -> Option<Record> {
    if install_pending(dir) {
        return None;
    }
    read_record(dir)
}

/// Plugin Runtime debug port recorded by lbctl ≥ v0.6.10 (`native_debug_port`,
/// omitted when it is the default 5401).
pub fn recorded_debug_port(dir: &Path) -> Option<u16> {
    let text = std::fs::read_to_string(dir.join("deployment.yaml")).ok()?;
    let value: serde_yaml::Value = serde_yaml::from_str(&text).ok()?;
    value.get("native_debug_port").and_then(|v| v.as_u64()).and_then(|p| u16::try_from(p).ok())
}

/// Total size in bytes of the files under `dir` (symlinks not followed).
/// Used to show uv download progress: uv prints nothing while it resolves
/// and fetches, but its cache under `<home>/tools/cache` keeps growing.
pub fn dir_size(dir: &Path) -> u64 {
    let mut total = 0;
    let mut stack = vec![dir.to_path_buf()];
    while let Some(path) = stack.pop() {
        let Ok(entries) = std::fs::read_dir(&path) else { continue };
        for entry in entries.flatten() {
            let Ok(kind) = entry.file_type() else { continue };
            if kind.is_dir() {
                stack.push(entry.path());
            } else if kind.is_file() {
                total += entry.metadata().map(|m| m.len()).unwrap_or(0);
            }
        }
    }
    total
}

/// `GET /healthz` on the local Core with a short timeout.
pub fn healthy(port: u16) -> bool {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(500)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));
    if stream
        .write_all(b"GET /healthz HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        .is_err()
    {
        return false;
    }
    let mut head = [0u8; 16];
    let mut read = 0;
    while read < head.len() {
        match stream.read(&mut head[read..]) {
            Ok(0) | Err(_) => break,
            Ok(n) => read += n,
        }
    }
    let line = String::from_utf8_lossy(&head[..read]);
    line.starts_with("HTTP/1.") && line.get(9..12) == Some("200")
}

/// True when nothing listens on the port (checked on all interfaces, which
/// is how Core binds).
pub fn port_free(port: u16) -> bool {
    TcpListener::bind(("0.0.0.0", port)).is_ok() && TcpListener::bind(("127.0.0.1", port)).is_ok()
}

/// First free port at or above `start`, skipping `avoid`.
pub fn pick_port(start: u16, avoid: &[u16]) -> Option<u16> {
    (start..start.saturating_add(200)).find(|p| !avoid.contains(p) && port_free(*p))
}

/// Last `lines` lines of the Core log (lbctl writes `<dir>/logs/langbot.log`).
pub fn log_tail(dir: &Path, lines: usize) -> String {
    let path = dir.join("logs").join("langbot.log");
    let Ok(mut file) = std::fs::File::open(path) else {
        return String::new();
    };
    let size = file.metadata().map(|m| m.len()).unwrap_or(0);
    let start = size.saturating_sub(64 * 1024);
    if file.seek(SeekFrom::Start(start)).is_err() {
        return String::new();
    }
    let mut buf = Vec::new();
    let _ = file.read_to_end(&mut buf);
    let text = String::from_utf8_lossy(&buf);
    let all: Vec<&str> = text.lines().collect();
    let skip = all.len().saturating_sub(lines);
    all[skip..].join("\n")
}

/// Tray labels follow the OS language; the panel decides on its own.
pub fn prefers_chinese() -> bool {
    ["LANG", "LC_ALL", "LC_MESSAGES"]
        .iter()
        .filter_map(|k| std::env::var(k).ok())
        .any(|v| v.to_lowercase().starts_with("zh"))
        || sys_locale_is_chinese()
}

#[cfg(target_os = "windows")]
fn sys_locale_is_chinese() -> bool {
    // GetUserDefaultUILanguage: primary language id 0x04 is Chinese.
    #[link(name = "kernel32")]
    extern "system" {
        fn GetUserDefaultUILanguage() -> u16;
    }
    unsafe { GetUserDefaultUILanguage() & 0x3ff == 0x04 }
}

#[cfg(target_os = "macos")]
fn sys_locale_is_chinese() -> bool {
    // `defaults` prints `(\n    "en-US",\n    "zh-Hans-CN"\n)`. Only the first
    // (preferred) language counts, matching the panel's navigator.language.
    std::process::Command::new("defaults")
        .args(["read", "-g", "AppleLanguages"])
        .output()
        .ok()
        .and_then(|o| {
            String::from_utf8_lossy(&o.stdout)
                .split(|c: char| c == '(' || c == ')' || c == ',' || c == '\n')
                .map(|item| item.trim().trim_matches('"').to_lowercase())
                .find(|item| !item.is_empty())
        })
        .is_some_and(|first| first.starts_with("zh"))
}

#[cfg(not(any(target_os = "windows", target_os = "macos")))]
fn sys_locale_is_chinese() -> bool {
    false
}
