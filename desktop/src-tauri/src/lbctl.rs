//! Drives the bundled lbctl sidecar. Every call uses `--output json`; stdout
//! carries one result envelope and stderr carries step lines such as
//! `  ✓ Install LangBot packages   35.7s`, which are forwarded to the panel.

use serde::Deserialize;
use tauri::{AppHandle, Emitter};
use tauri_plugin_shell::process::CommandEvent;
use tauri_plugin_shell::ShellExt;

use crate::instance;

#[derive(Deserialize)]
struct Envelope {
    ok: bool,
    error: Option<EnvelopeError>,
}

#[derive(Deserialize)]
struct EnvelopeError {
    message: String,
}

/// Runs `lbctl <args> --output json`, streaming stderr lines to the panel as
/// `lbctl-log` events. Returns the error message from the envelope on failure.
async fn call(app: &AppHandle, op: &str, args: &[String]) -> Result<(), String> {
    let mut argv: Vec<String> = args.to_vec();
    argv.extend(["--output".into(), "json".into()]);
    let (mut rx, _child) = app
        .shell()
        .sidecar("lbctl")
        .map_err(|e| format!("lbctl is missing from this build: {e}"))?
        .args(argv)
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
        Ok(envelope) if envelope.ok => Ok(()),
        Ok(envelope) => Err(envelope
            .error
            .map(|e| e.message)
            .unwrap_or_else(|| "lbctl reported a failure".into())),
        Err(_) if code == Some(0) => Ok(()),
        Err(_) => Err(format!(
            "lbctl exited with code {}: {}",
            code.map(|c| c.to_string()).unwrap_or_else(|| "?".into()),
            stderr_tail.join("\n")
        )),
    }
}

fn dir_args(action: &str) -> Vec<String> {
    vec![action.into(), "--dir".into(), instance::dir().to_string_lossy().into_owned()]
}

pub async fn perform(app: &AppHandle, op: &str) -> Result<(), String> {
    match op {
        "install" => install(app).await,
        "start" => call(app, op, &dir_args("start")).await,
        "stop" | "quit" => call(app, op, &dir_args("stop")).await,
        "restart" => call(app, op, &dir_args("restart")).await,
        "upgrade" => {
            let mut args = dir_args("upgrade");
            args.push("--yes".into());
            call(app, op, &args).await
        }
        other => Err(format!("unknown operation {other}")),
    }
}

async fn install(app: &AppHandle) -> Result<(), String> {
    let port = instance::pick_port(5300, &[]).ok_or("no free port near 5300")?;
    let debug_port = instance::pick_port(5401, &[port]).ok_or("no free port near 5401")?;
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
    call(app, "install", &dir_args("start")).await
}

fn dir_args_with(group: &str, action: &str) -> Vec<String> {
    vec![group.into(), action.into(), "--dir".into(), instance::dir().to_string_lossy().into_owned()]
}
