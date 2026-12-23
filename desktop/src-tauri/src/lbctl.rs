//! Drives the bundled lbctl sidecar. Every call uses `--output json`; stdout
//! carries one result envelope and stderr carries step lines such as
//! `  ✓ Install LangBot packages   35.7s`, which are forwarded to the panel.

use std::io::Read;
use std::process::{Command as StdCommand, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::Deserialize;
use tauri::{AppHandle, Emitter};
use tauri_plugin_shell::process::CommandEvent;
use tauri_plugin_shell::ShellExt;

use crate::{instance, settings};

/// PID of the lbctl call in flight, so quitting can cancel it.
static RUNNING: Mutex<Option<u32>> = Mutex::new(None);

/// `data.step` of the last failed lbctl envelope (e.g. "install_package"),
/// reported with failure telemetry.
static FAILED_STEP: Mutex<Option<String>> = Mutex::new(None);

pub fn take_failed_step() -> Option<String> {
    FAILED_STEP.lock().unwrap().take()
}

#[derive(Deserialize)]
struct Envelope {
    ok: bool,
    #[serde(default)]
    data: serde_json::Value,
    error: Option<EnvelopeError>,
}

#[derive(Deserialize)]
struct EnvelopeError {
    message: String,
}

/// Runs `lbctl <args> --output json`, streaming stderr lines to the panel as
/// `lbctl-log` events. Returns the envelope's `data` on success and its error
/// message on failure. Launcher environment variables are passed along so
/// they reach Core whenever lbctl starts it.
pub async fn call(app: &AppHandle, op: &str, args: &[String]) -> Result<serde_json::Value, String> {
    let mut argv: Vec<String> = args.to_vec();
    argv.extend(["--output".into(), "json".into()]);
    // Network path first (system proxy or the "off" marker), then the user's
    // own variables, which override it, then the UI language.
    let mut envs: Vec<(String, String)> = settings::proxy_env(app);
    envs.extend(settings::env(app).into_iter().map(|v| (v.name, v.value)));
    envs.extend(language_env());
    let (mut rx, child) = app
        .shell()
        .sidecar("lbctl")
        .map_err(|e| format!("lbctl is missing from this build: {e}"))?
        .args(argv)
        .envs(envs)
        .spawn()
        .map_err(|e| format!("failed to run lbctl: {e}"))?;
    // Only lifecycle operations are cancelled on quit; quick reads (list,
    // plans, version) must not overwrite the PID of an install in flight.
    let tracked = !matches!(op, "list" | "migrate_plan" | "version" | "check_update");
    if tracked {
        *RUNNING.lock().unwrap() = Some(child.pid());
    }
    let mut stdout = Vec::new();
    let mut stderr_tail: Vec<String> = Vec::new();
    let mut code = None;
    while let Some(event) = rx.recv().await {
        match event {
            CommandEvent::Stdout(bytes) => stdout.extend(bytes),
            CommandEvent::Stderr(bytes) => {
                let text = String::from_utf8_lossy(&bytes).to_string();
                for line in text.lines().map(str::trim_end).filter(|l| !l.trim().is_empty()) {
                    let _ = app.emit("lbctl-log", serde_json::json!({ "op": op, "line": line }));
                    stderr_tail.push(line.to_string());
                    if stderr_tail.len() > 20 {
                        stderr_tail.remove(0);
                    }
                }
            }
            CommandEvent::Terminated(payload) => code = payload.code,
            CommandEvent::Error(message) => stderr_tail.push(message),
            _ => {}
        }
    }
    if tracked {
        *RUNNING.lock().unwrap() = None;
    }
    envelope_result(&stdout, code, &stderr_tail)
}

fn envelope_result(stdout: &[u8], code: Option<i32>, stderr_tail: &[String]) -> Result<serde_json::Value, String> {
    match serde_json::from_slice::<Envelope>(stdout) {
        Ok(envelope) if envelope.ok => Ok(envelope.data),
        Ok(envelope) => {
            if let Some(step) = envelope.data.get("step").and_then(|v| v.as_str()) {
                *FAILED_STEP.lock().unwrap() = Some(step.to_string());
            }
            Err(envelope.error.map(|e| e.message).unwrap_or_else(|| "lbctl reported a failure".into()))
        }
        Err(_) if code == Some(0) => Ok(serde_json::Value::Null),
        Err(_) => Err(format!(
            "lbctl exited with code {}: {}",
            code.map(|c| c.to_string()).unwrap_or_else(|| "?".into()),
            stderr_tail.join("\n")
        )),
    }
}

/// Version of the bundled lbctl (`lbctl version`), for telemetry.
pub async fn version(app: &AppHandle) -> Option<String> {
    let data = call(app, "version", &["version".to_string()]).await.ok()?;
    data.get("version").and_then(|v| v.as_str()).map(String::from)
}

pub fn dir_args(action: &str) -> Vec<String> {
    vec![action.into(), "--dir".into(), instance::dir().to_string_lossy().into_owned()]
}

/// Language lbctl reports errors and step titles in ("zh" or "en"), set from
/// the panel's language. Empty: lbctl decides from LANG / the OS.
static LANGUAGE: Mutex<String> = Mutex::new(String::new());

pub fn set_language(lang: &str) {
    *LANGUAGE.lock().unwrap() = if lang == "zh" || lang == "en" { lang.to_string() } else { String::new() };
}

fn language_env() -> Option<(String, String)> {
    let lang = LANGUAGE.lock().unwrap().clone();
    (!lang.is_empty()).then(|| ("LBCTL_LANG".to_string(), lang))
}

/// Source instance (name or directory) for the next "migrate" operation,
/// set by the `migrate` command right before it starts the operation.
pub static MIGRATE_FROM: Mutex<Option<String>> = Mutex::new(None);

pub async fn perform(app: &AppHandle, op: &str) -> Result<(), String> {
    match op {
        "install" => install(app).await,
        "migrate" => migrate(app).await,
        "start" => call(app, op, &dir_args("start")).await.map(drop),
        "stop" | "quit" => call(app, op, &dir_args("stop")).await.map(drop),
        "restart" => call(app, op, &dir_args("restart")).await.map(drop),
        "upgrade" => {
            let mut args = dir_args("upgrade");
            // --verbose streams uv's per-package download lines live.
            args.extend(["--yes".into(), "--verbose".into()]);
            call(app, op, &args).await.map(drop)
        }
        other => Err(format!("unknown operation {other}")),
    }
}

/// Installs Desktop first when needed, then `lbctl migrate` from the chosen
/// instance: stops it, backs up Desktop's data, copies, starts Desktop and
/// rolls back on failure (all inside lbctl).
async fn migrate(app: &AppHandle) -> Result<(), String> {
    let from = MIGRATE_FROM.lock().unwrap().clone().ok_or("no source instance selected")?;
    if instance::read_installed(&instance::dir()).is_none() {
        install(app).await?;
    }
    let args: Vec<String> = vec![
        "migrate".into(),
        "--from".into(),
        from,
        "--to".into(),
        instance::dir().to_string_lossy().into_owned(),
        "--yes".into(),
        "--verbose".into(),
    ];
    call(app, "migrate", &args).await.map(drop)
}

/// Other lbctl-managed instances on this machine (`lbctl list`), Desktop's own
/// instance excluded.
pub async fn list_instances(app: &AppHandle) -> Result<Vec<serde_json::Value>, String> {
    let data = call(app, "list", &["list".to_string()]).await?;
    let own = instance::dir();
    Ok(data
        .get("instances")
        .and_then(|v| v.as_array())
        .map(|items| {
            items
                .iter()
                .filter(|item| {
                    // lbctl's registry can still list instances whose
                    // directory was deleted; offer only ones that exist.
                    let installed = item.get("status").and_then(|v| v.as_str()) != Some("not_installed");
                    item.get("dir")
                        .and_then(|d| d.as_str())
                        .map(std::path::Path::new)
                        .map(|d| installed && d.join("deployment.yaml").is_file() && !same_path(d, &own))
                        .unwrap_or(false)
                })
                .cloned()
                .collect()
        })
        .unwrap_or_default())
}

/// HTTP and Plugin Runtime debug ports of every instance lbctl knows about
/// (running or not), except Desktop's own.
async fn registered_ports(app: &AppHandle) -> Vec<u16> {
    let Ok(data) = call(app, "list", &["list".to_string()]).await else {
        return Vec::new();
    };
    let own = instance::dir();
    let mut ports = Vec::new();
    for item in data.get("instances").and_then(|v| v.as_array()).into_iter().flatten() {
        let dir = item.get("dir").and_then(|d| d.as_str()).map(std::path::PathBuf::from);
        if dir.as_deref().is_some_and(|d| same_path(d, &own)) {
            continue;
        }
        if let Some(port) = item.get("port").and_then(|p| p.as_u64()).and_then(|p| u16::try_from(p).ok()) {
            ports.push(port);
        }
        if let Some(debug) = dir.as_deref().and_then(instance::recorded_debug_port) {
            ports.push(debug);
        }
    }
    ports
}

fn same_path(a: &std::path::Path, b: &std::path::Path) -> bool {
    match (a.canonicalize(), b.canonicalize()) {
        (Ok(x), Ok(y)) => x == y,
        _ => a == b,
    }
}

/// `lbctl migrate --dry-run`: what migrating `from` into Desktop would do.
/// Needs Desktop installed (the target must exist).
pub async fn migrate_plan(app: &AppHandle, from: &str) -> Result<serde_json::Value, String> {
    let args: Vec<String> = vec![
        "migrate".into(),
        "--from".into(),
        from.into(),
        "--to".into(),
        instance::dir().to_string_lossy().into_owned(),
        "--dry-run".into(),
    ];
    call(app, "migrate_plan", &args).await
}

/// `lbctl sysconfig set <key> <value>`; returns lbctl's warnings (for
/// example an environment variable that overrides the key).
pub async fn sysconfig_set(app: &AppHandle, key: &str, value: &str) -> Result<Vec<String>, String> {
    let mut args = vec!["sysconfig".to_string(), "set".into(), key.into(), value.into()];
    args.extend(["--dir".into(), instance::dir().to_string_lossy().into_owned(), "--yes".into()]);
    let data = call(app, "configure", &args).await?;
    Ok(data
        .get("warnings")
        .and_then(|w| w.as_array())
        .map(|w| w.iter().filter_map(|v| v.as_str().map(String::from)).collect())
        .unwrap_or_default())
}

async fn install(app: &AppHandle) -> Result<(), String> {
    // 5400/5401/5410 are Plugin Runtime and Box ports of any native LangBot;
    // never hand them out as another role, or a later instance collides.
    const RESERVED: [u16; 3] = [5400, 5401, 5410];
    // A port that is free right now may still belong to a *stopped* lbctl
    // instance; lbctl refuses to register a second instance on the same
    // endpoint ("Registration conflict"), so skip every registered port too.
    let mut avoid: Vec<u16> = RESERVED.to_vec();
    avoid.extend(registered_ports(app).await);
    let port = instance::pick_port(5300, &avoid).ok_or("no free port near 5300")?;
    avoid.push(port);
    let debug_port = instance::pick_port(5401, &avoid).ok_or("no free port near 5401")?;
    let dir = instance::dir();
    instance::set_install_pending(&dir, true);
    let mut args = dir_args("install");
    args.extend([
        "--driver".into(),
        "native".into(),
        "--name".into(),
        instance::INSTANCE_NAME.into(),
        "--yes".into(),
        "--port".into(),
        port.to_string(),
        "--plugin-debug-port".into(),
        debug_port.to_string(),
        // Streams uv's "Downloading <pkg> (size)" / "Downloaded <pkg>" lines
        // as they happen, so a slow dependency install visibly progresses.
        "--verbose".into(),
    ]);
    call(app, "install", &args).await?;
    // The desktop app owns the lifecycle: LangBot runs while the app runs, so
    // drop the login item / LaunchAgent / user service lbctl registered.
    // Failure here is harmless (LangBot just also starts at login).
    let _ = call(app, "install", &dir_args_with("autostart", "disable")).await;
    // Disabling launchd autostart can unload the running service; start is a
    // no-op when it is still healthy.
    call(app, "install", &dir_args("start")).await?;
    instance::set_install_pending(&dir, false);
    Ok(())
}

fn dir_args_with(group: &str, action: &str) -> Vec<String> {
    vec![group.into(), action.into(), "--dir".into(), instance::dir().to_string_lossy().into_owned()]
}

/// Cancels the lbctl call in flight, if any, and waits up to `wait` for it
/// to end. lbctl turns SIGTERM into a cancelled context that also kills its
/// uv/pip process group; Windows has no SIGTERM, so kill the whole tree.
pub fn cancel_running(wait: Duration) {
    let deadline = Instant::now() + wait;
    let mut signalled = None;
    loop {
        let Some(pid) = *RUNNING.lock().unwrap() else { return };
        if Instant::now() >= deadline {
            return;
        }
        if signalled != Some(pid) {
            signal_terminate(pid);
            signalled = Some(pid);
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

#[cfg(unix)]
fn signal_terminate(pid: u32) {
    let _ = StdCommand::new("kill")
        .args(["-TERM", &pid.to_string()])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
}

#[cfg(windows)]
fn signal_terminate(pid: u32) {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let _ = StdCommand::new("taskkill")
        .args(["/PID", &pid.to_string(), "/T", "/F"])
        .creation_flags(CREATE_NO_WINDOW)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
}

/// Runs `lbctl <action...> --dir <instance> --output json` and waits for it on
/// the calling thread, killing it after `timeout`. Used while the app is
/// exiting, when the event loop is going away and `call` can't be awaited.
pub fn run_blocking(app: &AppHandle, action: &[&str], timeout: Duration) -> Result<(), String> {
    let mut args: Vec<String> = action.iter().map(|a| a.to_string()).collect();
    args.extend(["--dir".into(), instance::dir().to_string_lossy().into_owned(), "--output".into(), "json".into()]);
    // Converting keeps the sidecar path and, on Windows, CREATE_NO_WINDOW.
    let mut cmd: StdCommand = app
        .shell()
        .sidecar("lbctl")
        .map_err(|e| format!("lbctl is missing from this build: {e}"))?
        .args(args)
        .into();
    // stdout is one small JSON envelope, well under the pipe buffer.
    let mut child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("failed to run lbctl: {e}"))?;
    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("lbctl {} timed out", action.join(" ")));
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(100)),
            Err(e) => return Err(e.to_string()),
        }
    };
    let mut stdout = Vec::new();
    if let Some(mut out) = child.stdout.take() {
        let _ = out.read_to_end(&mut stdout);
    }
    envelope_result(&stdout, status.code(), &[]).map(drop)
}
