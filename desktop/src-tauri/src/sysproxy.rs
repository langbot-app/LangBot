//! The OS proxy (macOS network settings, Windows Internet Settings).
//!
//! An app started from Finder / the Start menu has no `*_PROXY` variables,
//! yet uv (reqwest) on macOS and Windows still uses the system proxy, while
//! lbctl's Go mirror probe does not: the probe and the real download took
//! different paths (LANG-983). When "pass the system proxy to LangBot" is on,
//! Desktop turns the system proxy into explicit variables for every lbctl
//! call, so lbctl's probe, uv and LangBot itself all use the same path.

use serde::Serialize;

#[derive(Debug, Default, Clone, PartialEq, Serialize)]
pub struct SystemProxy {
    pub http: Option<String>,
    pub https: Option<String>,
    pub socks: Option<String>,
    /// Bypass list as NO_PROXY entries.
    pub bypass: Vec<String>,
}

impl SystemProxy {
    pub fn is_empty(&self) -> bool {
        self.http.is_none() && self.https.is_none() && self.socks.is_none()
    }

    /// Environment variables equivalent to this proxy. Loopback is always
    /// bypassed: Core, the Plugin Runtime, Box and lbctl talk over 127.0.0.1.
    pub fn env(&self) -> Vec<(String, String)> {
        let mut vars = Vec::new();
        if self.is_empty() {
            return vars;
        }
        let http = self.http.clone().or_else(|| self.https.clone());
        let https = self.https.clone().or_else(|| self.http.clone());
        for (name, value) in [("HTTP_PROXY", &http), ("HTTPS_PROXY", &https), ("ALL_PROXY", &self.socks)] {
            if let Some(value) = value {
                vars.push((name.to_string(), value.clone()));
                vars.push((name.to_lowercase(), value.clone()));
            }
        }
        let mut bypass: Vec<String> = ["localhost", "127.0.0.1", "::1"].iter().map(|s| s.to_string()).collect();
        for entry in &self.bypass {
            if !entry.is_empty() && !bypass.contains(entry) {
                bypass.push(entry.clone());
            }
        }
        let no_proxy = bypass.join(",");
        vars.push(("NO_PROXY".into(), no_proxy.clone()));
        vars.push(("no_proxy".into(), no_proxy));
        vars
    }
}

/// Reads the current system proxy; empty when none is set or on Linux (where
/// the app inherits the session's environment anyway).
pub fn detect() -> SystemProxy {
    #[cfg(target_os = "macos")]
    {
        let output = std::process::Command::new("scutil").arg("--proxy").output();
        if let Ok(output) = output {
            return parse_scutil(&String::from_utf8_lossy(&output.stdout));
        }
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let output = std::process::Command::new("reg")
            .args(["query", r"HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings"])
            .creation_flags(CREATE_NO_WINDOW)
            .output();
        if let Ok(output) = output {
            return parse_windows_reg(&String::from_utf8_lossy(&output.stdout));
        }
    }
    SystemProxy::default()
}

/// Parses `scutil --proxy` (a plist-ish dictionary dump).
pub fn parse_scutil(text: &str) -> SystemProxy {
    let mut values = std::collections::HashMap::new();
    let mut bypass = Vec::new();
    let mut in_exceptions = false;
    for raw in text.lines() {
        let line = raw.trim();
        if in_exceptions {
            if line.starts_with('}') {
                in_exceptions = false;
            } else if let Some((_, value)) = line.split_once(" : ") {
                bypass.push(value.trim().to_string());
            }
            continue;
        }
        if line.starts_with("ExceptionsList") && line.ends_with('{') {
            in_exceptions = true;
            continue;
        }
        if let Some((key, value)) = line.split_once(" : ") {
            values.insert(key.trim().to_string(), value.trim().to_string());
        }
    }
    let get = |kind: &str, scheme: &str| -> Option<String> {
        if values.get(&format!("{kind}Enable")).map(String::as_str) != Some("1") {
            return None;
        }
        let host = values.get(&format!("{kind}Proxy"))?;
        let port = values.get(&format!("{kind}Port"))?;
        Some(format!("{scheme}://{host}:{port}"))
    };
    SystemProxy {
        http: get("HTTP", "http"),
        https: get("HTTPS", "http"),
        socks: get("SOCKS", "socks5h"),
        bypass,
    }
}

/// Parses `reg query ...\Internet Settings` output (ProxyEnable, ProxyServer,
/// ProxyOverride).
pub fn parse_windows_reg(text: &str) -> SystemProxy {
    let mut enabled = false;
    let mut server = String::new();
    let mut overrides = String::new();
    for line in text.lines() {
        let parts: Vec<&str> = line.split_whitespace().collect();
        if parts.len() < 3 {
            continue;
        }
        let value = parts[2..].join(" ");
        match parts[0] {
            "ProxyEnable" => enabled = value == "0x1" || value == "1",
            "ProxyServer" => server = value,
            "ProxyOverride" => overrides = value,
            _ => {}
        }
    }
    if !enabled || server.is_empty() {
        return SystemProxy::default();
    }
    let with_scheme = |value: &str, scheme: &str| {
        if value.contains("://") { value.to_string() } else { format!("{scheme}://{value}") }
    };
    let mut proxy = SystemProxy::default();
    if server.contains('=') {
        for part in server.split(';') {
            let Some((kind, address)) = part.split_once('=') else { continue };
            match kind.trim().to_ascii_lowercase().as_str() {
                "http" => proxy.http = Some(with_scheme(address.trim(), "http")),
                "https" => proxy.https = Some(with_scheme(address.trim(), "http")),
                "socks" => proxy.socks = Some(with_scheme(address.trim(), "socks5h")),
                _ => {}
            }
        }
    } else {
        let address = with_scheme(server.trim(), "http");
        proxy.http = Some(address.clone());
        proxy.https = Some(address);
    }
    proxy.bypass = overrides
        .split(';')
        .map(str::trim)
        .filter(|entry| !entry.is_empty() && *entry != "<local>")
        .map(String::from)
        .collect();
    proxy
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn macos_scutil_clash_style() {
        let text = "<dictionary> {\n  ExceptionsList : <array> {\n    0 : 127.0.0.1\n    1 : localhost\n    2 : *.local\n  }\n  ExcludeSimpleHostnames : 1\n  HTTPEnable : 1\n  HTTPPort : 7890\n  HTTPProxy : 127.0.0.1\n  HTTPSEnable : 1\n  HTTPSPort : 7890\n  HTTPSProxy : 127.0.0.1\n  SOCKSEnable : 1\n  SOCKSPort : 7890\n  SOCKSProxy : 127.0.0.1\n}\n";
        let proxy = parse_scutil(text);
        assert_eq!(proxy.http.as_deref(), Some("http://127.0.0.1:7890"));
        assert_eq!(proxy.https.as_deref(), Some("http://127.0.0.1:7890"));
        assert_eq!(proxy.socks.as_deref(), Some("socks5h://127.0.0.1:7890"));
        assert_eq!(proxy.bypass, vec!["127.0.0.1", "localhost", "*.local"]);
        let env: std::collections::HashMap<_, _> = proxy.env().into_iter().collect();
        assert_eq!(env["HTTPS_PROXY"], "http://127.0.0.1:7890");
        assert_eq!(env["https_proxy"], "http://127.0.0.1:7890");
        assert_eq!(env["NO_PROXY"], "localhost,127.0.0.1,::1,*.local");
    }

    #[test]
    fn macos_scutil_disabled() {
        let proxy = parse_scutil("<dictionary> {\n  HTTPEnable : 0\n  HTTPSEnable : 0\n}\n");
        assert!(proxy.is_empty());
        assert!(proxy.env().is_empty());
    }

    #[test]
    fn windows_single_server() {
        let text = "\nHKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings\n    ProxyEnable    REG_DWORD    0x1\n    ProxyServer    REG_SZ    127.0.0.1:7890\n    ProxyOverride    REG_SZ    localhost;127.*;<local>\n";
        let proxy = parse_windows_reg(text);
        assert_eq!(proxy.http.as_deref(), Some("http://127.0.0.1:7890"));
        assert_eq!(proxy.https.as_deref(), Some("http://127.0.0.1:7890"));
        assert_eq!(proxy.bypass, vec!["localhost", "127.*"]);
    }

    #[test]
    fn windows_per_protocol_and_disabled() {
        let text = "    ProxyEnable    REG_DWORD    0x1\n    ProxyServer    REG_SZ    http=10.0.0.2:3128;https=10.0.0.2:3129;socks=10.0.0.2:1080\n";
        let proxy = parse_windows_reg(text);
        assert_eq!(proxy.http.as_deref(), Some("http://10.0.0.2:3128"));
        assert_eq!(proxy.https.as_deref(), Some("http://10.0.0.2:3129"));
        assert_eq!(proxy.socks.as_deref(), Some("socks5h://10.0.0.2:1080"));
        let off = parse_windows_reg("    ProxyEnable    REG_DWORD    0x0\n    ProxyServer    REG_SZ    127.0.0.1:7890\n");
        assert!(off.is_empty());
    }
}
