//! Drives the bundled lbctl sidecar. Every call uses `--output json`; stdout
//! carries one result envelope and stderr carries step lines such as
//! `  ✓ Install LangBot packages   35.7s`, which are forwarded to the panel.

use std::process::{Command as StdCommand, Stdio};
use std::time::{Duration, Instant};

use serde::Deserialize;
use tauri::{AppHandle, Emitter};
use tauri_plugin_shell::process::CommandEvent;
use tauri_plugin_shell::ShellExt;

use crate::{instance, settings};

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
    let envs: Vec<(String, String)> = settings::env(app).into_iter().map(|v| (v.name, v.value)).collect();
    let (mut rx, _child) = app
        .shell()
        .sidecar("lbctl")
        .map_err(|e| format!("lbctl is missing from this build: {e}"))?
        .args(argv)
        .envs(envs)
        .spawn()
        .map_err(|e| format!("failed to run lbctl: {e}"))?;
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
    match serde_json::from_slice::<Envelope>(&stdout) {
        Ok(envelope) if envelope.ok => Ok(envelope.data),
        Ok(envelope) => Err(envelope
            .error
            .map(|e| e.message)
            .unwrap_or_else(|| "lbctl reported a failure".into())),
        Err(_) if code == Some(0) => Ok(serde_json::Value::Null),
        Err(_) => Err(format!(
            "lbctl exited with code {}: {}",
            code.map(|c| c.to_string()).unwrap_or_else(|| "?".into()),
            stderr_tail.join("\n")
        )),
    }
}

pub fn dir_args(action: &str) -> Vec<String> {
    vec![action.into(), "--dir".into(), instance::dir().to_string_lossy().into_owned()]
}

pub async fn perform(app: &AppHandle, op: &str) -> Result<(), String> {
    match op {
        "install" => install(app).await,
        "start" => call(app, op, &dir_args("start")).await.map(drop),
        "stop" | "quit" => call(app, op, &dir_args("stop")).await.map(drop),
        "restart" => call(app, op, &dir_args("restart")).await.map(drop),
        "upgrade" => {
            let mut args = dir_args("upgrade");
            args.push("--yes".into());
            call(app, op, &args).await.map(drop)
        }
        other => Err(format!("unknown operation {other}")),
    }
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
    let port = instance::pick_port(5300, &RESERVED).ok_or("no free port near 5300")?;
    let debug_port = instance::pick_port(5401, &[port, 5400, 5410]).ok_or("no free port near 5401")?;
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
    ]);
    call(app, "install", &args).await?;
    // The desktop app owns the lifecycle: LangBot runs while the app runs, so
    // drop the login item / LaunchAgent / user service lbctl registered.
    // Failure here is harmless (LangBot just also starts at login).
    let _ = call(app, "install", &dir_args_with("autostart", "disable")).await;
    // Disabling launchd autostart can unload the running service; start is a
    // no-op when it is still healthy.
    call(app, "install", &dir_args("start")).await.map(drop)
}

fn dir_args_with(group: &str, action: &str) -> Vec<String> {
    vec![group.into(), action.into(), "--dir".into(), instance::dir().to_string_lossy().into_owned()]
}

/// Runs `lbctl stop` and waits for it on the calling thread, killing it after
/// `timeout`. Used while the app is exiting, when the async runtime and the
/// event loop are going away and `call` can no longer be awaited.
pub fn stop_blocking(app: &AppHandle, timeout: Duration) -> Result<(), String> {
    let mut args = dir_args("stop");
    args.extend(["--output".into(), "json".into()]);
    // Converting keeps the sidecar path and, on Windows, CREATE_NO_WINDOW.
    let mut cmd: StdCommand = app
        .shell()
        .sidecar("lbctl")
        .map_err(|e| format!("lbctl is missing from this build: {e}"))?
        .args(args)
        .into();
    let mut child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("failed to run lbctl: {e}"))?;
    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(status)) => return Err(format!("lbctl stop exited with {status}")),
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err("lbctl stop timed out".into());
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(100)),
            Err(e) => return Err(e.to_string()),
        }
    }
}
