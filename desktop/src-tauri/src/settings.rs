//! Runtime settings shown in the launcher.
//!
//! Two layers:
//! - Core configuration keys in `<instance>/data/config.yaml`. They are read
//!   here directly and written only through `lbctl sysconfig set`, which keeps
//!   the file's layout and reports environment overrides.
//! - Launcher environment variables, stored in the app config directory and
//!   passed to every lbctl call. lbctl's native runner inherits its own
//!   environment, so they reach Core, the Plugin Runtime and Box on the next
//!   start (e.g. `HTTPS_PROXY`, `BOX__BACKEND`).

use std::path::PathBuf;

use serde::{Deserialize, Serialize};
use serde_json::Value as Json;
use tauri::{AppHandle, Manager};

use crate::instance;

/// Config keys the settings page may change. Anything else goes through
/// "Open config.yaml".
pub const EDITABLE_KEYS: &[&str] = &[
    "proxy.http",
    "proxy.https",
    "api.webhook_prefix",
    "plugin.github_mirror.enabled",
    "plugin.tool_call_timeout_seconds",
    "box.enabled",
    "box.backend",
];

/// Variables lbctl sets itself or that would break the managed runtime.
const RESERVED_ENV: &[&str] = &[
    "PATH",
    "VIRTUAL_ENV",
    "PYTHONHOME",
    "PYTHONPATH",
    "LANGBOT_HOME",
    "LANGBOT_DATA_ROOT",
    "API__PORT",
    "UV_PYTHON_INSTALL_DIR",
    "UV_CACHE_DIR",
];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EnvVar {
    pub name: String,
    pub value: String,
}

#[derive(Debug, Default, Serialize, Deserialize)]
struct DesktopSettings {
    #[serde(default)]
    env: Vec<EnvVar>,
    /// Pass the OS proxy to lbctl, uv and LangBot as *_PROXY variables.
    /// None = default (on).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pass_system_proxy: Option<bool>,
    /// Check for launcher and LangBot updates in the background.
    /// None = default (on).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    auto_check_updates: Option<bool>,
}

#[derive(Serialize)]
pub struct RuntimeSettings {
    /// Current value of every key in EDITABLE_KEYS (null when absent).
    values: serde_json::Map<String, Json>,
    /// False until Core has started once and written config.yaml.
    config_exists: bool,
    config_path: String,
    env: Vec<EnvVar>,
    pass_system_proxy: bool,
    /// The OS proxy as detected right now (empty when none).
    system_proxy: crate::sysproxy::SystemProxy,
    port: Option<u16>,
    endpoint: Option<String>,
    version: Option<String>,
    instance_dir: String,
}

pub fn config_path() -> PathBuf {
    instance::dir().join("data").join("config.yaml")
}

fn settings_file(app: &AppHandle) -> Option<PathBuf> {
    app.path().app_config_dir().ok().map(|dir| dir.join("settings.json"))
}

fn load(app: &AppHandle) -> DesktopSettings {
    settings_file(app)
        .and_then(|path| std::fs::read_to_string(path).ok())
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or_default()
}

/// Launcher environment variables to pass to lbctl.
pub fn env(app: &AppHandle) -> Vec<EnvVar> {
    load(app).env
}

pub fn pass_system_proxy(app: &AppHandle) -> bool {
    load(app).pass_system_proxy.unwrap_or(true)
}

pub fn set_pass_system_proxy(app: &AppHandle, on: bool) -> Result<(), String> {
    let mut settings = load(app);
    settings.pass_system_proxy = Some(on);
    write(app, &settings)
}

pub fn auto_check_updates(app: &AppHandle) -> bool {
    load(app).auto_check_updates.unwrap_or(true)
}

pub fn set_auto_check_updates(app: &AppHandle, on: bool) -> Result<(), String> {
    let mut settings = load(app);
    settings.auto_check_updates = Some(on);
    write(app, &settings)
}

/// How the launcher's own update requests reach the network.
#[derive(Debug, PartialEq)]
pub enum NetworkPath {
    /// No proxy at all ("pass the system proxy" is off).
    Direct,
    /// An HTTP(S) proxy URL.
    Proxy(String),
    /// Nothing configured or detected.
    Default,
}

/// The network path for update checks and downloads, matching what lbctl, uv
/// and LangBot get: a proxy from the user's environment variables first, then
/// the system proxy when passing it is on. SOCKS-only setups are not used
/// (the updater's HTTP client has no SOCKS support) and go direct.
pub fn updater_proxy(app: &AppHandle) -> NetworkPath {
    let pass = pass_system_proxy(app);
    let system = if pass { crate::sysproxy::detect() } else { Default::default() };
    pick_proxy(&env(app), pass, &system)
}

fn pick_proxy(env: &[EnvVar], pass_system_proxy: bool, system: &crate::sysproxy::SystemProxy) -> NetworkPath {
    let usable = |value: &str| {
        let value = value.trim();
        (value.starts_with("http://") || value.starts_with("https://")).then(|| value.to_string())
    };
    for name in ["HTTPS_PROXY", "ALL_PROXY", "HTTP_PROXY"] {
        if let Some(url) = env.iter().find(|v| v.name.eq_ignore_ascii_case(name)).and_then(|v| usable(&v.value)) {
            return NetworkPath::Proxy(url);
        }
    }
    if !pass_system_proxy {
        return NetworkPath::Direct;
    }
    match system.https.as_deref().or(system.http.as_deref()).and_then(usable) {
        Some(url) => NetworkPath::Proxy(url),
        None => NetworkPath::Default,
    }
}

fn write(app: &AppHandle, settings: &DesktopSettings) -> Result<(), String> {
    let path = settings_file(app).ok_or("no app config directory")?;
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    let text = serde_json::to_string_pretty(settings).map_err(|e| e.to_string())?;
    std::fs::write(path, text).map_err(|e| e.to_string())
}

/// Variables every lbctl call gets for the network path: the system proxy
/// when passing it is on, otherwise a marker telling lbctl not to use it.
/// The user's own environment variables are applied after these and win.
pub fn proxy_env(app: &AppHandle) -> Vec<(String, String)> {
    if pass_system_proxy(app) {
        crate::sysproxy::detect().env()
    } else {
        vec![("LBCTL_SYSTEM_PROXY".into(), "off".into())]
    }
}

pub fn validate_env(vars: &[EnvVar]) -> Result<Vec<EnvVar>, String> {
    let mut clean = Vec::new();
    for var in vars {
        let name = var.name.trim();
        if name.is_empty() {
            continue;
        }
        let valid = name.chars().next().is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
            && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_');
        if !valid {
            return Err(format!("invalid environment variable name: {name}"));
        }
        if RESERVED_ENV.iter().any(|r| r.eq_ignore_ascii_case(name)) {
            return Err(format!("{name} is managed by LangBot Desktop and cannot be overridden"));
        }
        clean.push(EnvVar { name: name.to_string(), value: var.value.clone() });
    }
    Ok(clean)
}

pub fn save_env(app: &AppHandle, vars: Vec<EnvVar>) -> Result<(), String> {
    let mut settings = load(app);
    settings.env = vars;
    write(app, &settings)
}

fn lookup<'a>(root: &'a serde_yaml::Value, key: &str) -> Option<&'a serde_yaml::Value> {
    key.split('.').try_fold(root, |node, part| node.get(part))
}

pub fn read(app: &AppHandle) -> RuntimeSettings {
    let path = config_path();
    let parsed: Option<serde_yaml::Value> =
        std::fs::read_to_string(&path).ok().and_then(|text| serde_yaml::from_str(&text).ok());
    let mut values = serde_json::Map::new();
    for key in EDITABLE_KEYS {
        let value = parsed
            .as_ref()
            .and_then(|root| lookup(root, key))
            .and_then(|v| serde_json::to_value(v).ok())
            .unwrap_or(Json::Null);
        values.insert((*key).to_string(), value);
    }
    let record = instance::read_record(&instance::dir());
    RuntimeSettings {
        values,
        config_exists: parsed.is_some(),
        config_path: path.to_string_lossy().into_owned(),
        env: env(app),
        pass_system_proxy: pass_system_proxy(app),
        system_proxy: crate::sysproxy::detect(),
        port: record.as_ref().map(|r| r.port),
        endpoint: record.as_ref().map(|r| r.endpoint.clone()),
        version: record.as_ref().map(|r| r.core_version.clone()),
        instance_dir: instance::dir().to_string_lossy().into_owned(),
    }
}

/// Renders a value as the argument `lbctl sysconfig set` expects. lbctl keeps
/// an existing string key a string and stores the argument verbatim (so no
/// quoting), and parses other keys as YAML that must match the existing type;
/// the only numeric key here is a float, so whole numbers get a ".0".
pub fn sysconfig_arg(value: &Json) -> Result<String, String> {
    match value {
        Json::String(text) => Ok(text.clone()),
        Json::Bool(flag) => Ok(flag.to_string()),
        Json::Number(number) => {
            let float = number.as_f64().ok_or("invalid number")?;
            if !float.is_finite() {
                return Err("invalid number".into());
            }
            Ok(if float.fract() == 0.0 { format!("{float:.1}") } else { float.to_string() })
        }
        _ => Err("only text, true/false and numbers can be set here".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sysconfig_args_match_lbctl_parsing() {
        // Verified against lbctl v0.6.9 `sysconfig set`: strings verbatim,
        // float keys reject "300" but accept "300.0".
        assert_eq!(sysconfig_arg(&Json::String(String::new())).unwrap(), "");
        assert_eq!(sysconfig_arg(&Json::String("http://127.0.0.1:7890".into())).unwrap(), "http://127.0.0.1:7890");
        assert_eq!(sysconfig_arg(&Json::Bool(false)).unwrap(), "false");
        assert_eq!(sysconfig_arg(&serde_json::json!(300)).unwrap(), "300.0");
        assert_eq!(sysconfig_arg(&serde_json::json!(12.5)).unwrap(), "12.5");
        assert!(sysconfig_arg(&serde_json::json!([1])).is_err());
        assert!(sysconfig_arg(&Json::Null).is_err());
    }

    #[test]
    fn env_validation() {
        let ok = validate_env(&[
            EnvVar { name: " HTTPS_PROXY ".into(), value: "http://p:1".into() },
            EnvVar { name: "".into(), value: "ignored".into() },
        ])
        .unwrap();
        assert_eq!(ok.len(), 1);
        assert_eq!(ok[0].name, "HTTPS_PROXY");
        assert!(validate_env(&[EnvVar { name: "1BAD".into(), value: String::new() }]).is_err());
        assert!(validate_env(&[EnvVar { name: "path".into(), value: String::new() }]).is_err());
        assert!(validate_env(&[EnvVar { name: "A-B".into(), value: String::new() }]).is_err());
    }

    #[test]
    fn updater_proxy_follows_the_launcher_network_settings() {
        use crate::sysproxy::SystemProxy;
        let var = |name: &str, value: &str| EnvVar { name: name.into(), value: value.into() };
        let system = SystemProxy { https: Some("http://127.0.0.1:7890".into()), ..Default::default() };
        // The user's own variable wins, whatever the system proxy switch says.
        assert_eq!(pick_proxy(&[var("https_proxy", "http://10.0.0.1:8080")], false, &system), NetworkPath::Proxy("http://10.0.0.1:8080".into()));
        assert_eq!(pick_proxy(&[], true, &system), NetworkPath::Proxy("http://127.0.0.1:7890".into()));
        assert_eq!(pick_proxy(&[], false, &system), NetworkPath::Direct);
        assert_eq!(pick_proxy(&[], true, &SystemProxy::default()), NetworkPath::Default);
        // SOCKS only: nothing the updater can use.
        let socks = SystemProxy { socks: Some("socks5h://127.0.0.1:7890".into()), ..Default::default() };
        assert_eq!(pick_proxy(&[var("ALL_PROXY", "socks5://127.0.0.1:7890")], true, &socks), NetworkPath::Default);
    }

    #[test]
    fn dotted_lookup() {
        let root: serde_yaml::Value =
            serde_yaml::from_str("box:\n  enabled: true\n  backend: host\nproxy:\n  http: ''\n").unwrap();
        assert_eq!(lookup(&root, "box.backend").and_then(|v| v.as_str()), Some("host"));
        assert_eq!(lookup(&root, "box.enabled").and_then(|v| v.as_bool()), Some(true));
        assert!(lookup(&root, "box.runtime.endpoint").is_none());
    }
}
