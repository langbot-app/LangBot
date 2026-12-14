//! LangBot Desktop: a tray app that installs and runs a local LangBot through
//! the bundled `lbctl` sidecar. All install/start/stop/upgrade logic lives in
//! lbctl's native driver; this shell only drives it and shows the state.

mod instance;
mod lbctl;
mod session;
mod settings;
mod sysproxy;
mod telemetry;
mod updates;

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde::Serialize;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, RunEvent, State, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_opener::OpenerExt;

/// Cloud CTA target. UTM tags let Space attribute sign-ups to the desktop app.
pub const CLOUD_URL: &str =
    "https://cloud.langbot.app/?utm_source=langbot_desktop&utm_medium=app&utm_campaign=desktop_beta";

/// Core's first start (migrations + cold bytecode) took ~140 s on a fast
/// server, so allow a generous window before calling a start a failure.
const START_GRACE: Duration = Duration::from_secs(600);

#[derive(Default)]
struct AppState {
    /// The lbctl operation in flight, if any ("install", "start", ...).
    busy: Mutex<Option<String>>,
    /// Set when a start was issued; the UI shows "starting" until healthy.
    starting_since: Mutex<Option<Instant>>,
    last_error: Mutex<Option<String>>,
    /// Set once LangBot has been stopped as part of quitting, so the final
    /// `RunEvent::Exit` does not stop it a second time.
    stopped_for_exit: AtomicBool,
    /// Version the launcher was updated from, when this launch follows a
    /// launcher update.
    updated_from: Mutex<Option<String>>,
}

#[derive(Serialize, Clone)]
struct Status {
    /// not_installed | installing | starting | running | stopping | stopped | upgrading | restarting | configuring | migrating | updating_app
    phase: String,
    version: Option<String>,
    endpoint: Option<String>,
    instance_dir: String,
    last_error: Option<String>,
    app_version: String,
}

fn compute_status(app: &AppHandle, state: &AppState) -> Status {
    let dir = instance::dir();
    let record = instance::read_installed(&dir);
    let busy = state.busy.lock().unwrap().clone();
    let healthy = record.as_ref().map(|r| instance::healthy(r.port)).unwrap_or(false);
    let phase = if let Some(op) = busy.as_deref() {
        match op {
            "install" => "installing",
            "stop" | "quit" => "stopping",
            "upgrade" => "upgrading",
            "restart" => "restarting",
            "configure" => "configuring",
            "migrate" => "migrating",
            "app_update" => "updating_app",
            _ => "starting",
        }
        .to_string()
    } else if record.is_none() {
        "not_installed".to_string()
    } else if healthy {
        *state.starting_since.lock().unwrap() = None;
        "running".to_string()
    } else {
        let mut since = state.starting_since.lock().unwrap();
        match *since {
            Some(t) if t.elapsed() < START_GRACE => "starting".to_string(),
            Some(_) => {
                *since = None;
                *state.last_error.lock().unwrap() = Some(
                    "LangBot did not become healthy in time. Open the logs folder to see why.".into(),
                );
                "stopped".to_string()
            }
            None => "stopped".to_string(),
        }
    };
    Status {
        phase,
        version: record.as_ref().map(|r| r.core_version.clone()),
        endpoint: record.as_ref().map(|r| r.endpoint.clone()),
        instance_dir: dir.to_string_lossy().into_owned(),
        last_error: state.last_error.lock().unwrap().clone(),
        app_version: app.package_info().version.to_string(),
    }
}

#[tauri::command]
fn status(app: AppHandle, state: State<'_, AppState>) -> Status {
    compute_status(&app, &state)
}

/// Runs one lbctl lifecycle operation in the background. Returns an error
/// immediately if another operation is still running.
fn run_op(app: &AppHandle, op: &str) -> Result<(), String> {
    run_op_from(app, op, "panel")
}

/// `run_op`, recording where the action came from (panel / tray / startup).
fn run_op_from(app: &AppHandle, op: &str, source: &str) -> Result<(), String> {
    let state = app.state::<AppState>();
    {
        let mut busy = state.busy.lock().unwrap();
        if let Some(current) = busy.as_deref() {
            return Err(format!("busy: {current}"));
        }
        *busy = Some(op.to_string());
    }
    *state.last_error.lock().unwrap() = None;
    let app = app.clone();
    let op = op.to_string();
    let source = source.to_string();
    tauri::async_runtime::spawn(async move {
        let started = Instant::now();
        let _ = lbctl::take_failed_step();
        let result = lbctl::perform(&app, &op).await;
        let mut event = telemetry::Event::ok(&op).with("source", source.as_str());
        if op == "migrate" {
            let driver = MIGRATE_DRIVER.lock().unwrap().take().unwrap_or_default();
            let driver = if driver.contains("docker") { "docker" } else if driver.is_empty() { "" } else { "native" };
            event = event.with("migrate_from_driver", driver);
        }
        event.duration_ms = started.elapsed().as_millis() as u64;
        if let Err(message) = &result {
            event.outcome = "error";
            event.error = Some(message.as_str());
            if let Some(step) = lbctl::take_failed_step() {
                event = event.with("failed_step", step);
            }
        }
        telemetry::send(&app, event);
        let state = app.state::<AppState>();
        match &result {
            Ok(()) if matches!(op.as_str(), "install" | "start" | "restart" | "upgrade" | "migrate") => {
                *state.starting_since.lock().unwrap() = Some(Instant::now());
            }
            Ok(()) => {
                *state.starting_since.lock().unwrap() = None;
                if op == "quit" {
                    state.stopped_for_exit.store(true, Ordering::SeqCst);
                }
            }
            Err(message) => *state.last_error.lock().unwrap() = Some(message.clone()),
        }
        *state.busy.lock().unwrap() = None;
        let _ = app.emit("op-finished", serde_json::json!({ "op": op, "ok": result.is_ok(), "error": result.err() }));
        let status = compute_status(&app, &state);
        let _ = app.emit("status", status);
        // An install or upgrade changes what counts as "update available".
        let _ = app.emit("updates", updates::snapshot(&app));
        if op == "quit" {
            app.exit(0);
        }
    });
    Ok(())
}

#[tauri::command]
fn install(app: AppHandle) -> Result<(), String> {
    run_op(&app, "install")
}

#[tauri::command]
fn start(app: AppHandle) -> Result<(), String> {
    run_op(&app, "start")
}

#[tauri::command]
fn stop(app: AppHandle) -> Result<(), String> {
    run_op(&app, "stop")
}

#[tauri::command]
fn restart(app: AppHandle) -> Result<(), String> {
    run_op(&app, "restart")
}

#[tauri::command]
fn upgrade(app: AppHandle) -> Result<(), String> {
    run_op(&app, "upgrade")
}

#[tauri::command]
fn get_settings(app: AppHandle) -> settings::RuntimeSettings {
    settings::read(&app)
}

#[tauri::command]
async fn list_instances(app: AppHandle) -> Result<Vec<serde_json::Value>, String> {
    lbctl::list_instances(&app).await
}

#[tauri::command]
async fn migrate_plan(app: AppHandle, from: String) -> Result<serde_json::Value, String> {
    lbctl::migrate_plan(&app, &from).await
}

/// Starts migrating `from` (an instance dir from `list_instances`) into
/// Desktop. `driver` is only reported with telemetry.
#[tauri::command]
fn migrate(app: AppHandle, from: String, driver: Option<String>, source: Option<String>) -> Result<(), String> {
    *lbctl::MIGRATE_FROM.lock().unwrap() = Some(from);
    *MIGRATE_DRIVER.lock().unwrap() = driver;
    run_op_from(&app, "migrate", source.as_deref().unwrap_or("panel"))
}

/// Source driver of the migration in flight, for telemetry.
static MIGRATE_DRIVER: Mutex<Option<String>> = Mutex::new(None);

#[tauri::command]
fn get_telemetry(app: AppHandle) -> bool {
    telemetry::enabled(&app)
}

#[tauri::command]
fn set_telemetry(app: AppHandle, enabled: bool) {
    telemetry::set_enabled(&app, enabled);
}

#[derive(serde::Deserialize)]
struct ConfigChange {
    key: String,
    value: serde_json::Value,
}

#[derive(Serialize)]
struct SaveResult {
    warnings: Vec<String>,
    restarted: bool,
}

/// Applies config.yaml changes through `lbctl sysconfig set`, stores the
/// launcher environment variables, then restarts LangBot when asked and it
/// is running. Holds the busy slot so no lifecycle operation interleaves.
#[tauri::command]
async fn save_settings(
    app: AppHandle,
    changes: Vec<ConfigChange>,
    env: Vec<settings::EnvVar>,
    pass_system_proxy: Option<bool>,
    restart: bool,
) -> Result<SaveResult, String> {
    for change in &changes {
        if !settings::EDITABLE_KEYS.contains(&change.key.as_str()) {
            return Err(format!("{} cannot be changed here", change.key));
        }
    }
    let env = settings::validate_env(&env)?;
    let env_count = env.len();
    let rendered: Vec<(String, String)> = changes
        .iter()
        .map(|c| settings::sysconfig_arg(&c.value).map(|v| (c.key.clone(), v)))
        .collect::<Result<_, _>>()?;
    if instance::read_record(&instance::dir()).is_none() {
        return Err("LangBot is not installed".into());
    }
    let state = app.state::<AppState>();
    {
        let mut busy = state.busy.lock().unwrap();
        if let Some(current) = busy.as_deref() {
            return Err(format!("busy: {current}"));
        }
        *busy = Some("configure".into());
    }
    let result = async {
        settings::save_env(&app, env)?;
        if let Some(on) = pass_system_proxy {
            settings::set_pass_system_proxy(&app, on)?;
        }
        let mut warnings = Vec::new();
        for (key, value) in &rendered {
            warnings.extend(lbctl::sysconfig_set(&app, key, value).await?);
        }
        let running = instance::read_record(&instance::dir()).is_some_and(|r| instance::healthy(r.port));
        let restarted = restart && running;
        if restarted {
            *state.busy.lock().unwrap() = Some("restart".into());
            lbctl::call(&app, "restart", &lbctl::dir_args("restart")).await?;
            *state.starting_since.lock().unwrap() = Some(Instant::now());
        }
        Ok::<_, String>(SaveResult { warnings, restarted })
    }
    .await;
    let changed_keys: Vec<serde_json::Value> = rendered.iter().map(|(k, _)| k.clone().into()).collect();
    let mut event = telemetry::Event::ok("configure")
        .with("source", "settings")
        .with("changed_keys", changed_keys)
        .with("env_count", env_count as u64);
    if let Err(message) = &result {
        event.outcome = "error";
        event.error = Some(message.as_str());
    }
    telemetry::send(&app, event);
    *state.busy.lock().unwrap() = None;
    let _ = app.emit("status", compute_status(&app, &state));
    result
}

/// The last update check's results (launcher and LangBot).
#[tauri::command]
fn get_updates(app: AppHandle) -> updates::Info {
    updates::snapshot(&app)
}

/// Checks for a newer launcher and a newer LangBot release now.
#[tauri::command]
async fn check_updates(app: AppHandle, source: Option<String>) -> updates::Info {
    updates::check(&app, source.as_deref().unwrap_or("panel")).await
}

#[tauri::command]
fn set_auto_check_updates(app: AppHandle, enabled: bool) -> Result<(), String> {
    settings::set_auto_check_updates(&app, enabled)
}

/// Downloads and installs the launcher update found by the last check, then
/// restarts the app. Progress arrives as `app-update` events.
#[tauri::command]
fn install_app_update(app: AppHandle) -> Result<(), String> {
    updates::install_app_update(&app)
}

/// The version this launch was updated from, when the previous run installed
/// a launcher update (shown once as "updated to ...").
#[tauri::command]
fn updated_from(state: State<'_, AppState>) -> Option<String> {
    state.updated_from.lock().unwrap().clone()
}

/// Opens config.yaml in the default editor; falls back to revealing it.
#[tauri::command]
fn open_config_file(app: AppHandle) -> Result<(), String> {
    let path = settings::config_path();
    if !path.is_file() {
        return Err("config.yaml does not exist yet; start LangBot once first".into());
    }
    let text = path.to_string_lossy().into_owned();
    if app.opener().open_path(text.clone(), None::<&str>).is_ok() {
        return Ok(());
    }
    app.opener().reveal_item_in_dir(path).map_err(|e| e.to_string())
}

fn endpoint() -> Result<String, String> {
    instance::read_installed(&instance::dir())
        .map(|r| r.endpoint)
        .ok_or_else(|| "LangBot is not installed".to_string())
}

/// Opens the LangBot web UI in its own app window. The window loads a remote
/// (localhost) URL and is not listed in any capability, so it has no IPC.
///
/// Must stay `async`: sync commands run on the main thread, and on Windows
/// `WebviewWindowBuilder::build()` there deadlocks waiting for the event loop
/// (blank WebView2 window, frozen panel; LANG-985).
#[tauri::command]
async fn open_dashboard(app: AppHandle, source: Option<String>) -> Result<(), String> {
    show_dashboard(&app, source)
}

fn show_dashboard(app: &AppHandle, source: Option<String>) -> Result<(), String> {
    let url = endpoint()?;
    telemetry::send(app, telemetry::Event::ok("open_dashboard").with("source", source.unwrap_or_else(|| "panel".into())));
    if let Some(window) = app.get_webview_window("dashboard") {
        let _ = window.unminimize();
        window.show().map_err(|e| e.to_string())?;
        return window.set_focus().map_err(|e| e.to_string());
    }
    if session::running() {
        // A browser sign-in is already pending; the window opens when it ends.
        return Ok(());
    }
    // Signing in may wait minutes for the browser, so the window is built
    // once the URL is known, off the caller's thread.
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let signed_in = {
            let (app, base) = (app.clone(), url.clone());
            tauri::async_runtime::spawn_blocking(move || session::window_url(&app, &base, false))
                .await
                .unwrap_or_else(|_| url.clone())
        };
        if let Err(message) = build_dashboard(&app, &url, &signed_in) {
            eprintln!("failed to open the LangBot window: {message}");
        }
    });
    Ok(())
}

/// Builds the LangBot window for the local WebUI at `base`, first loading
/// `initial` (a signed-in `/auth/launcher` URL or `base` itself).
fn build_dashboard(app: &AppHandle, base: &str, initial: &str) -> Result<(), String> {
    if let Some(window) = app.get_webview_window("dashboard") {
        let _ = window.unminimize();
        let _ = window.show();
        return window.set_focus().map_err(|e| e.to_string());
    }
    let parsed = tauri::Url::parse(base).map_err(|e| e.to_string())?;
    let initial = tauri::Url::parse(initial).map_err(|e| e.to_string())?;
    let local_origin = parsed.origin();
    let opener = app.clone();
    let base = base.to_string();
    WebviewWindowBuilder::new(app, "dashboard", WebviewUrl::External(initial))
        .title("LangBot")
        .inner_size(1280.0, 820.0)
        .min_inner_size(900.0, 600.0)
        .center()
        .initialization_script(&dashboard_init_script(app))
        // The window only ever shows the local LangBot. Anything else, above
        // all Space / LangBot Account OAuth, opens in the system browser,
        // where the user is signed in and third-party sign-in providers work
        // (they refuse embedded WebViews).
        .on_navigation(move |target| {
            if target.origin() == local_origin || matches!(target.scheme(), "about" | "data" | "blob") {
                return true;
            }
            if session::is_window_sign_in(target, &parsed) {
                // "Sign in with LangBot Account" inside the window: sign in
                // through the launcher, then load the signed-in session here.
                let (app, base) = (opener.clone(), base.clone());
                tauri::async_runtime::spawn(async move {
                    let fresh_app = app.clone();
                    let next = tauri::async_runtime::spawn_blocking(move || session::window_url(&fresh_app, &base, true))
                        .await;
                    if let (Ok(next), Some(window)) = (next, app.get_webview_window("dashboard")) {
                        if let Ok(url) = tauri::Url::parse(&next) {
                            if url.path() == "/auth/launcher" {
                                let _ = window.navigate(url);
                            }
                            let _ = window.unminimize();
                            let _ = window.show();
                            let _ = window.set_focus();
                        }
                    }
                });
                return false;
            }
            if matches!(target.scheme(), "http" | "https" | "mailto") {
                let _ = opener.opener().open_url(target.as_str(), None::<&str>);
            }
            false
        })
        .build()
        .map(|_| ())
        .map_err(|e| e.to_string())
}

#[tauri::command]
fn cancel_login() {
    session::cancel_login();
}

/// Injected into the LangBot window before the WebUI loads. Marks the page as
/// running inside Desktop (the WebUI switches Space OAuth to the system
/// browser + handoff flow when it sees this) and turns `target=_blank` links
/// and `window.open` to other sites into plain navigations, which the
/// navigation guard above sends to the system browser. WKWebView would
/// otherwise ignore them silently.
fn dashboard_init_script(app: &AppHandle) -> String {
    let marker = serde_json::json!({ "version": app.package_info().version.to_string() });
    format!(
        r#"(function () {{
  window.__LANGBOT_DESKTOP__ = Object.freeze({marker});
  var external = function (href) {{
    try {{ return new URL(href, location.href).origin !== location.origin; }} catch (e) {{ return false; }}
  }};
  document.addEventListener('click', function (event) {{
    var link = event.target && event.target.closest ? event.target.closest('a[href]') : null;
    if (!link || event.defaultPrevented) return;
    // A WebView has no tabs: new-tab links load here (local) or reach the
    // navigation guard (external, which opens the system browser).
    if (link.target === '_blank' || external(link.href)) {{
      event.preventDefault();
      location.href = link.href;
    }}
  }}, true);
  var open = window.open;
  window.open = function (url) {{
    if (url && external(String(url))) {{ location.href = String(url); return null; }}
    return open.apply(window, arguments);
  }};
}})();"#
    )
}

#[tauri::command]
fn open_in_browser(app: AppHandle, source: Option<String>) -> Result<(), String> {
    let url = endpoint()?;
    telemetry::send(&app, telemetry::Event::ok("open_browser").with("source", source.unwrap_or_else(|| "panel".into())));
    app.opener().open_url(url, None::<&str>).map_err(|e| e.to_string())
}

#[tauri::command]
fn open_cloud(app: AppHandle, source: Option<String>) -> Result<(), String> {
    telemetry::send(&app, telemetry::Event::ok("cloud_cta_click").with("source", source.unwrap_or_else(|| "panel".into())));
    app.opener().open_url(CLOUD_URL, None::<&str>).map_err(|e| e.to_string())
}

#[tauri::command]
fn open_link(app: AppHandle, url: String) -> Result<(), String> {
    // Only our own sites; the panel never needs anything else.
    let allowed = ["https://langbot.app", "https://docs.langbot.app", "https://space.langbot.app", "https://cloud.langbot.app"];
    if !allowed.iter().any(|prefix| url == *prefix || url.starts_with(&format!("{prefix}/")) || url.starts_with(&format!("{prefix}?"))) {
        return Err("link not allowed".into());
    }
    app.opener().open_url(url, None::<&str>).map_err(|e| e.to_string())
}

#[tauri::command]
fn open_folder(app: AppHandle, kind: String) -> Result<(), String> {
    let dir = instance::dir();
    let path = match kind.as_str() {
        "logs" => dir.join("logs"),
        "data" => dir.join("data"),
        _ => dir,
    };
    app.opener().open_path(path.to_string_lossy(), None::<&str>).map_err(|e| e.to_string())
}

/// Bytes in lbctl's uv cache (`<home>/tools/cache`), polled by the panel to
/// show download progress while uv is otherwise silent.
#[tauri::command]
async fn download_bytes() -> u64 {
    tauri::async_runtime::spawn_blocking(|| instance::dir_size(&instance::home().join("tools").join("cache")))
        .await
        .unwrap_or(0)
}

#[tauri::command]
fn log_tail(lines: Option<usize>) -> String {
    instance::log_tail(&instance::dir(), lines.unwrap_or(200))
}

fn show_main(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn quit(app: &AppHandle) {
    let installed = instance::read_record(&instance::dir()).is_some();
    if !installed || run_op_from(app, "quit", "tray").is_err() {
        // Nothing to stop, or another operation is running: exit now and let
        // the RunEvent::Exit handler stop LangBot synchronously.
        app.exit(0);
        return;
    }
    // Hide windows while LangBot stops; run_op exits the app when done.
    for (_, window) in app.webview_windows() {
        let _ = window.hide();
    }
}

/// Stops LangBot on the way out unless the tray "Quit" already did. Blocks
/// (bounded) because nothing async runs after `RunEvent::Exit`.
fn stop_before_exit(app: &AppHandle) {
    let state = app.state::<AppState>();
    if state.stopped_for_exit.swap(true, Ordering::SeqCst) {
        return;
    }
    for (_, window) in app.webview_windows() {
        let _ = window.hide();
    }
    // An install/start still running holds lbctl's deployment lock, and a
    // concurrent `lbctl stop` gives up after 5 s. Cancel it first; lbctl
    // handles SIGTERM by killing its uv/pip process group.
    lbctl::cancel_running(Duration::from_secs(20));
    let dir = instance::dir();
    if instance::read_record(&dir).is_none() {
        return;
    }
    if let Err(message) = lbctl::run_blocking(app, &["stop"], Duration::from_secs(45)) {
        eprintln!("failed to stop LangBot on exit: {message}");
    }
    if instance::install_pending(&dir) {
        // The install may have been cut off after lbctl registered login
        // autostart but before the app disabled it.
        let _ = lbctl::run_blocking(app, &["autostart", "disable"], Duration::from_secs(20));
    }
}

/// Tray labels by menu id. Defaults follow the OS language until the panel
/// sends its own (in the language picked in Settings) via `set_ui_prefs`.
fn default_tray_labels() -> std::collections::HashMap<String, String> {
    let zh = instance::prefers_chinese();
    [
        ("panel", "打开控制面板", "Open control panel"),
        ("dashboard", "打开 LangBot", "Open LangBot"),
        ("start", "启动", "Start"),
        ("stop", "停止", "Stop"),
        ("settings", "设置", "Settings"),
        ("updates", "检查更新", "Check for updates"),
        ("cloud", "需要 24 小时在线？试试 LangBot Cloud", "Need 24/7 uptime? Try LangBot Cloud"),
        ("quit", "退出（停止 LangBot）", "Quit (stops LangBot)"),
    ]
    .into_iter()
    .map(|(id, zh_text, en_text)| (id.to_string(), (if zh { zh_text } else { en_text }).to_string()))
    .collect()
}

fn tray_menu(app: &AppHandle, labels: &std::collections::HashMap<String, String>) -> tauri::Result<Menu<tauri::Wry>> {
    let fallback = default_tray_labels();
    let label = |id: &str| labels.get(id).or_else(|| fallback.get(id)).cloned().unwrap_or_default();
    let panel = MenuItem::with_id(app, "panel", label("panel"), true, None::<&str>)?;
    let dashboard = MenuItem::with_id(app, "dashboard", label("dashboard"), true, None::<&str>)?;
    let start = MenuItem::with_id(app, "start", label("start"), true, None::<&str>)?;
    let stop = MenuItem::with_id(app, "stop", label("stop"), true, None::<&str>)?;
    let settings_item = MenuItem::with_id(app, "settings", label("settings"), true, None::<&str>)?;
    let updates_item = MenuItem::with_id(app, "updates", label("updates"), true, None::<&str>)?;
    let cloud = MenuItem::with_id(app, "cloud", label("cloud"), true, None::<&str>)?;
    let quit_item = MenuItem::with_id(app, "quit", label("quit"), true, None::<&str>)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let sep3 = PredefinedMenuItem::separator(app)?;
    Menu::with_items(app, &[&panel, &dashboard, &sep1, &start, &stop, &settings_item, &updates_item, &sep2, &cloud, &sep3, &quit_item])
}

/// Language and tray labels chosen in the panel. Rebuilds the tray menu and
/// tells lbctl which language to report errors and steps in (zh or en).
#[tauri::command]
fn set_ui_prefs(app: AppHandle, tray_labels: std::collections::HashMap<String, String>, lbctl_language: String) -> Result<(), String> {
    lbctl::set_language(&lbctl_language);
    let menu = tray_menu(&app, &tray_labels).map_err(|e| e.to_string())?;
    if let Some(tray) = app.tray_by_id("main") {
        tray.set_menu(Some(menu)).map_err(|e| e.to_string())?;
    }
    Ok(())
}

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let menu = tray_menu(app, &default_tray_labels())?;
    TrayIconBuilder::with_id("main")
        .icon(app.default_window_icon().cloned().expect("bundle icon"))
        .tooltip("LangBot")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "panel" => show_main(app),
            "dashboard" => {
                // Off the event-loop thread, like the async command (Windows deadlock).
                let app = app.clone();
                tauri::async_runtime::spawn(async move {
                    if show_dashboard(&app, Some("tray".into())).is_err() {
                        show_main(&app);
                    }
                });
            }
            "start" => {
                let _ = run_op_from(app, "start", "tray");
                show_main(app);
            }
            "stop" => {
                let _ = run_op_from(app, "stop", "tray");
            }
            "settings" => {
                show_main(app);
                let _ = app.emit_to("main", "open-settings", ());
            }
            "updates" => {
                show_main(app);
                let _ = app.emit_to("main", "check-updates", ());
            }
            "cloud" => {
                let _ = open_cloud(app.clone(), Some("tray".into()));
            }
            "quit" => quit(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                show_main(tray.app_handle());
            }
        })
        .build(app)?;
    Ok(())
}

pub fn run() {
    // The update test kit is built with its own home, so a test build never
    // manages the instance of a real install on the same machine. lbctl
    // inherits the variable.
    if let Some(name) = option_env!("LANGBOT_DESKTOP_TEST_HOME").filter(|name| !name.is_empty()) {
        if std::env::var_os("LANGBOT_HOME").filter(|v| !v.is_empty()).is_none() {
            if let Some(home) = dirs::home_dir() {
                std::env::set_var("LANGBOT_HOME", home.join(name));
            }
        }
    }
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| show_main(app)))
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(AppState::default())
        .manage(updates::UpdateState::default())
        .invoke_handler(tauri::generate_handler![
            status,
            install,
            start,
            stop,
            restart,
            upgrade,
            open_dashboard,
            open_in_browser,
            open_cloud,
            open_link,
            open_folder,
            log_tail,
            get_settings,
            save_settings,
            get_updates,
            check_updates,
            set_auto_check_updates,
            install_app_update,
            updated_from,
            open_config_file,
            get_telemetry,
            set_telemetry,
            list_instances,
            migrate_plan,
            migrate,
            set_ui_prefs,
            cancel_login,
            download_bytes
        ])
        .setup(|app| {
            build_tray(app.handle())?;
            // Opening the app means "I want my bot running": start an
            // installed but stopped instance right away.
            let handle = app.handle().clone();
            if let Some(record) = instance::read_installed(&instance::dir()) {
                if !instance::healthy(record.port) {
                    let _ = run_op_from(&handle, "start", "startup");
                }
            }
            // How a launcher update started by the previous run ended, then
            // background update checks.
            *app.state::<AppState>().updated_from.lock().unwrap() = updates::report_finished_update(app.handle());
            updates::start_background(app.handle());
            // app_launch after learning the bundled lbctl version.
            let launch = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                if let Some(version) = lbctl::version(&launch).await {
                    telemetry::set_lbctl_version(&version);
                }
                telemetry::send(&launch, telemetry::Event::ok("app_launch").with("source", "startup"));
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            // Closing the panel keeps LangBot running in the tray.
            if let WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == "main" {
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building LangBot Desktop");

    app.run(|app, event| match event {
        #[cfg(target_os = "macos")]
        RunEvent::Reopen { .. } => show_main(app),
        RunEvent::ExitRequested { api, code, .. } => {
            // Last window closed: stay in the tray. Explicit exits carry a code.
            if code.is_none() {
                api.prevent_exit();
            }
        }
        // Every way out ends here, including ones that skip ExitRequested:
        // the macOS app menu / Cmd+Q / logout go straight from
        // applicationWillTerminate to Exit. The process ends when this
        // returns, so LangBot has to be stopped synchronously.
        RunEvent::Exit => stop_before_exit(app),
        _ => {
            let _ = app;
        }
    });
}
