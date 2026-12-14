//! Update checks for the launcher and for LangBot, and the launcher's
//! self-update.
//!
//! - LangBot (Core): `lbctl upgrade --dry-run` names the release an upgrade
//!   would install; the upgrade itself stays the "upgrade" lifecycle operation.
//! - Launcher: the Tauri updater reads a release manifest, downloads the
//!   package for this OS and CPU, verifies its signature against the public key
//!   in `tauri.conf.json`, and installs it: on macOS it swaps the `.app` bundle
//!   in place, on Windows it runs the NSIS installer, which relaunches the app.
//!
//! LangBot is stopped before the launcher is replaced. On Windows that is
//! required: the detached `lbctl _native-run` supervisor runs from the bundled
//! `lbctl.exe`, and the installer cannot overwrite a running executable. The
//! relaunched app starts LangBot again, as every app start does.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_updater::{Update, UpdaterExt};

use crate::{instance, lbctl, settings, telemetry, AppState};

/// How often an automatic check runs while the app stays open.
const CHECK_INTERVAL: Duration = Duration::from_secs(6 * 60 * 60);
/// The first automatic check waits for the app (and a LangBot start) to settle.
const FIRST_CHECK_DELAY: Duration = Duration::from_secs(20);

#[derive(Default)]
pub struct UpdateState {
    info: Mutex<Info>,
    /// The launcher update found by the last check, ready to download.
    pending: Mutex<Option<Update>>,
    checking: AtomicBool,
    installing: AtomicBool,
}

#[derive(Serialize, Clone, Default)]
pub struct AppUpdate {
    current: String,
    latest: Option<String>,
    available: bool,
    /// Why this install cannot update itself in place: "read_only" (macOS: run
    /// from the disk image or translocated by Gatekeeper) or "unsupported".
    blocked: Option<&'static str>,
    error: Option<String>,
}

#[derive(Serialize, Clone, Default)]
pub struct CoreUpdate {
    current: Option<String>,
    latest: Option<String>,
    available: bool,
    error: Option<String>,
}

#[derive(Serialize, Clone, Default)]
pub struct Info {
    app: AppUpdate,
    core: CoreUpdate,
    /// Unix seconds of the last finished check.
    checked_at: Option<u64>,
    checking: bool,
    installing: bool,
    auto_check: bool,
}

/// One step of the launcher update, sent to the panel as `app-update`.
#[derive(Serialize, Clone)]
struct Progress<'a> {
    /// downloading | verifying | stopping | installing | restarting | failed
    phase: &'a str,
    version: &'a str,
    downloaded: u64,
    total: Option<u64>,
    error: Option<String>,
}

fn emit_progress(app: &AppHandle, phase: &str, version: &str, downloaded: u64, total: Option<u64>, error: Option<String>) {
    let _ = app.emit("app-update", Progress { phase, version, downloaded, total, error });
}

fn now_secs() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

/// True when release tag `candidate` is newer than `current` ("v4.12.2").
/// Tags that are not plain dotted numbers only count as newer when different.
fn newer(candidate: &str, current: &str) -> bool {
    fn parts(tag: &str) -> Option<Vec<u64>> {
        tag.trim().trim_start_matches('v').split('.').map(|p| p.parse().ok()).collect()
    }
    match (parts(candidate), parts(current)) {
        (Some(a), Some(b)) => a > b,
        _ => candidate.trim() != current.trim(),
    }
}

/// The current update state: the last check's results against what is
/// installed right now.
pub fn snapshot(app: &AppHandle) -> Info {
    let state = app.state::<UpdateState>();
    let mut info = state.info.lock().unwrap().clone();
    info.app.current = app.package_info().version.to_string();
    info.app.blocked = install_blocker();
    info.core.current = instance::read_installed(&instance::dir()).map(|r| r.core_version);
    info.core.available = match (&info.core.latest, &info.core.current) {
        (Some(latest), Some(current)) => newer(latest, current),
        _ => false,
    };
    info.checking = state.checking.load(Ordering::SeqCst);
    info.installing = state.installing.load(Ordering::SeqCst);
    info.auto_check = settings::auto_check_updates(app);
    info
}

fn updater(app: &AppHandle) -> Result<tauri_plugin_updater::Updater, String> {
    let mut builder = app
        .updater_builder()
        // The check request only; a download has no overall limit, just the
        // stall detection below.
        .timeout(Duration::from_secs(20))
        .configure_client(|client| client.connect_timeout(Duration::from_secs(15)).read_timeout(Duration::from_secs(60)));
    // Same network path as lbctl, uv and LangBot (Settings → System proxy).
    // A manifest served from this machine (the update test kit) is never
    // reachable through a proxy.
    let path = if local_endpoints(app) { settings::NetworkPath::Direct } else { settings::updater_proxy(app) };
    match path {
        settings::NetworkPath::Direct => builder = builder.no_proxy(),
        settings::NetworkPath::Proxy(url) => {
            if let Ok(url) = url.parse() {
                builder = builder.proxy(url);
            }
        }
        settings::NetworkPath::Default => {}
    }
    builder.build().map_err(|e| e.to_string())
}

/// Whether every configured manifest endpoint is on this machine.
fn local_endpoints(app: &AppHandle) -> bool {
    let endpoints: Vec<&str> = app
        .config()
        .plugins
        .0
        .get("updater")
        .and_then(|updater| updater.get("endpoints"))
        .and_then(|endpoints| endpoints.as_array())
        .map(|endpoints| endpoints.iter().filter_map(|e| e.as_str()).collect())
        .unwrap_or_default();
    !endpoints.is_empty() && endpoints.iter().all(|endpoint| is_loopback_url(endpoint))
}

fn is_loopback_url(url: &str) -> bool {
    let Some((_, rest)) = url.split_once("://") else { return false };
    let authority = rest.split(['/', '?', '#']).next().unwrap_or_default();
    let host_port = authority.rsplit('@').next().unwrap_or_default();
    let host = match host_port.strip_prefix('[') {
        Some(v6) => v6.split(']').next().unwrap_or_default(),
        None => host_port.split(':').next().unwrap_or_default(),
    };
    host.eq_ignore_ascii_case("localhost") || host.parse::<std::net::IpAddr>().is_ok_and(|ip| ip.is_loopback())
}

async fn check_app(app: &AppHandle) -> Result<Option<Update>, String> {
    updater(app)?.check().await.map_err(|e| e.to_string())
}

/// The release `lbctl upgrade` would install. None when LangBot is not
/// installed or another operation is running (the last result is kept).
async fn check_core(app: &AppHandle) -> Option<Result<String, String>> {
    instance::read_installed(&instance::dir())?;
    if app.state::<AppState>().busy.lock().unwrap().is_some() {
        return None;
    }
    let mut args = lbctl::dir_args("upgrade");
    args.push("--dry-run".into());
    Some(lbctl::call(app, "check_update", &args).await.and_then(|data| {
        ["latest_version", "target_version"]
            .iter()
            .find_map(|name| data.get(*name).and_then(|v| v.as_str()).map(String::from))
            .ok_or_else(|| "lbctl did not report a version".to_string())
    }))
}

/// Checks both the launcher and LangBot. `source` is who asked: "auto",
/// "panel", "settings" or "tray".
pub async fn check(app: &AppHandle, source: &str) -> Info {
    let state = app.state::<UpdateState>();
    if state.checking.swap(true, Ordering::SeqCst) {
        return snapshot(app);
    }
    let _ = app.emit("updates", snapshot(app));
    let core_task = {
        let app = app.clone();
        tauri::async_runtime::spawn(async move { check_core(&app).await })
    };
    let app_result = check_app(app).await;
    let core_result = core_task.await.unwrap_or(None);
    {
        let mut info = state.info.lock().unwrap();
        match &app_result {
            Ok(update) => {
                info.app.latest = update.as_ref().map(|u| u.version.clone());
                info.app.available = update.is_some();
                info.app.error = None;
            }
            Err(message) => info.app.error = Some(message.clone()),
        }
        match &core_result {
            Some(Ok(latest)) => {
                info.core.latest = Some(latest.clone());
                info.core.error = None;
            }
            Some(Err(message)) => info.core.error = Some(message.clone()),
            None => {}
        }
        info.checked_at = Some(now_secs());
    }
    if let Ok(update) = app_result {
        // Keep an update that is being installed; a failed check keeps the
        // previous one too.
        if !state.installing.load(Ordering::SeqCst) {
            *state.pending.lock().unwrap() = update;
        }
    }
    state.checking.store(false, Ordering::SeqCst);
    let info = snapshot(app);
    if source != "auto" {
        let error = [info.app.error.as_deref(), info.core.error.as_deref()].into_iter().flatten().collect::<Vec<_>>().join("; ");
        let mut event = telemetry::Event::ok("check_update")
            .with("source", source)
            .with("app_update_available", info.app.available)
            .with("core_update_available", info.core.available);
        if !error.is_empty() {
            event.outcome = "error";
            event.error = Some(error.as_str());
        }
        telemetry::send(app, event);
    }
    let _ = app.emit("updates", info.clone());
    info
}

/// Checks on a schedule while the app is open, when automatic checks are on.
/// Wakes every few minutes and compares wall-clock time, so a check also
/// happens soon after the computer wakes from a long sleep.
pub fn start_background(app: &AppHandle) {
    let app = app.clone();
    std::thread::spawn(move || {
        std::thread::sleep(FIRST_CHECK_DELAY);
        loop {
            let last = app.state::<UpdateState>().info.lock().unwrap().checked_at;
            let due = last.is_none_or(|at| now_secs().saturating_sub(at) >= CHECK_INTERVAL.as_secs());
            if due && settings::auto_check_updates(&app) {
                tauri::async_runtime::block_on(check(&app, "auto"));
            }
            std::thread::sleep(Duration::from_secs(600));
        }
    });
}

/// `LangBot.app` for `.../LangBot.app/Contents/MacOS/<binary>`.
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
fn bundle_of(executable: &Path) -> Option<PathBuf> {
    let bundle = executable.ancestors().nth(3)?;
    (bundle.extension().is_some_and(|e| e == "app")).then(|| bundle.to_path_buf())
}

/// Why this install cannot replace itself, if it cannot. Checked once: moving
/// the app means reopening it.
fn install_blocker() -> Option<&'static str> {
    static BLOCKER: OnceLock<Option<&'static str>> = OnceLock::new();
    *BLOCKER.get_or_init(detect_blocker)
}

fn detect_blocker() -> Option<&'static str> {
    if cfg!(debug_assertions) {
        // `tauri dev` runs an unbundled binary; there is nothing to replace.
        return Some("unsupported");
    }
    #[cfg(target_os = "macos")]
    {
        let Some(bundle) = std::env::current_exe().ok().as_deref().and_then(bundle_of) else {
            return Some("unsupported");
        };
        // An app opened from the mounted disk image, or a quarantined app
        // opened from Downloads (Gatekeeper runs it from a random read-only
        // "AppTranslocation" mount), cannot be replaced in place.
        if bundle.to_string_lossy().contains("/AppTranslocation/") {
            return Some("read_only");
        }
        if let Some(parent) = bundle.parent() {
            let probe = parent.join(format!(".langbot-update-probe-{}", std::process::id()));
            match std::fs::File::create(&probe) {
                Ok(_) => {
                    let _ = std::fs::remove_file(&probe);
                }
                Err(e) if e.kind() == std::io::ErrorKind::ReadOnlyFilesystem => return Some("read_only"),
                // Not writable for this user (a standard account and
                // /Applications): the updater asks for an administrator.
                Err(_) => {}
            }
        }
        None
    }
    #[cfg(windows)]
    {
        None
    }
    #[cfg(not(any(target_os = "macos", windows)))]
    {
        Some("unsupported")
    }
}

/// Written before the launcher is replaced and read by the next launch, which
/// is the only place the outcome is known (on Windows this process exits as
/// soon as the installer starts).
#[derive(Serialize, Deserialize)]
struct PendingRecord {
    from: String,
    to: String,
    started_at: u64,
}

fn pending_file(app: &AppHandle) -> Option<PathBuf> {
    app.path().app_config_dir().ok().map(|dir| dir.join("update-pending.json"))
}

fn write_pending(app: &AppHandle, record: &PendingRecord) {
    if let (Some(path), Ok(text)) = (pending_file(app), serde_json::to_string(record)) {
        if let Some(parent) = path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let _ = std::fs::write(path, text);
    }
}

fn clear_pending(app: &AppHandle) {
    if let Some(path) = pending_file(app) {
        let _ = std::fs::remove_file(path);
    }
}

/// Reports how the launcher update started by the previous run ended.
/// Returns the version updated from when this launch is the updated app.
pub fn report_finished_update(app: &AppHandle) -> Option<String> {
    let path = pending_file(app)?;
    let record: PendingRecord = serde_json::from_str(&std::fs::read_to_string(&path).ok()?).ok()?;
    let _ = std::fs::remove_file(&path);
    let current = app.package_info().version.to_string();
    let updated = current == record.to;
    let mut event = telemetry::Event::ok("app_update")
        .with("source", "startup")
        .with("from_version", record.from.as_str())
        .with("to_version", record.to.as_str());
    event.duration_ms = now_secs().saturating_sub(record.started_at).saturating_mul(1000);
    if !updated {
        event.outcome = "error";
        event.error = Some("the app restarted on the previous version");
    }
    telemetry::send(app, event);
    updated.then_some(record.from)
}

/// Starts downloading and installing the launcher update found by the last
/// check. Progress arrives as `app-update` events; on success the app
/// restarts as the new version.
pub fn install_app_update(app: &AppHandle) -> Result<(), String> {
    if let Some(reason) = install_blocker() {
        return Err(format!("this install cannot update itself ({reason})"));
    }
    let state = app.state::<UpdateState>();
    let update = state.pending.lock().unwrap().clone().ok_or("no update found; check for updates first")?;
    if state.installing.swap(true, Ordering::SeqCst) {
        return Err("busy: app_update".into());
    }
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let started = Instant::now();
        emit_progress(&app, "downloading", &update.version, 0, None, None);
        // Read the manifest again: the release may have been corrected or
        // superseded since the last check, and a retry after a failed
        // signature check must not reuse the signature that failed. When the
        // manifest cannot be read, the update already found is tried as is.
        let update = match check_app(&app).await {
            Ok(Some(fresh)) => {
                let state = app.state::<UpdateState>();
                state.info.lock().unwrap().app.latest = Some(fresh.version.clone());
                *state.pending.lock().unwrap() = Some(fresh.clone());
                fresh
            }
            _ => update,
        };
        // Returns only on failure: success ends in a restart.
        if let Err(message) = run_install(&app, &update).await {
            clear_pending(&app);
            let mut event = telemetry::Event::ok("app_update")
                .with("source", "panel")
                .with("from_version", update.current_version.as_str())
                .with("to_version", update.version.as_str());
            event.outcome = "error";
            event.duration_ms = started.elapsed().as_millis() as u64;
            event.error = Some(message.as_str());
            telemetry::send(&app, event);
            app.state::<UpdateState>().installing.store(false, Ordering::SeqCst);
            emit_progress(&app, "failed", &update.version, 0, None, Some(message));
            let _ = app.emit("updates", snapshot(&app));
        }
    });
    Ok(())
}

async fn run_install(app: &AppHandle, update: &Update) -> Result<(), String> {
    let version = update.version.as_str();
    emit_progress(app, "downloading", version, 0, None, None);
    let _ = app.emit("updates", snapshot(app));

    // LangBot keeps running while the package downloads.
    let downloaded = AtomicU64::new(0);
    let total_seen = AtomicU64::new(0);
    let last_emit = Mutex::new(Instant::now());
    let bytes = update
        .download(
            |chunk, total| {
                let so_far = downloaded.fetch_add(chunk as u64, Ordering::Relaxed) + chunk as u64;
                total_seen.store(total.unwrap_or(0), Ordering::Relaxed);
                let mut last = last_emit.lock().unwrap();
                if last.elapsed() >= Duration::from_millis(120) || Some(so_far) == total {
                    *last = Instant::now();
                    emit_progress(app, "downloading", version, so_far, total, None);
                }
            },
            || {
                let size = downloaded.load(Ordering::Relaxed);
                emit_progress(app, "verifying", version, size, Some(size), None);
            },
        )
        .await
        .map_err(|e| e.to_string())?;
    let size = bytes.len() as u64;

    // From here LangBot is affected, so no lifecycle operation may interleave.
    let state = app.state::<AppState>();
    {
        let mut busy = state.busy.lock().unwrap();
        if let Some(current) = busy.as_deref() {
            return Err(format!("busy: {current}"));
        }
        *busy = Some("app_update".into());
    }
    let record = instance::read_record(&instance::dir());
    let was_running = record.as_ref().is_some_and(|r| instance::healthy(r.port))
        || state.starting_since.lock().unwrap().is_some();
    let _ = app.emit("status", crate::compute_status(app, &state));

    let installed = async {
        if record.is_some() {
            emit_progress(app, "stopping", version, size, Some(size), None);
            lbctl::call(app, "stop", &lbctl::dir_args("stop")).await?;
            *state.starting_since.lock().unwrap() = None;
        }
        emit_progress(app, "installing", version, size, Some(size), None);
        write_pending(app, &PendingRecord { from: update.current_version.clone(), to: update.version.clone(), started_at: now_secs() });
        // Blocking work: unpacking and swapping the bundle on macOS (which
        // may wait on an administrator prompt), launching the installer on
        // Windows (which then exits this process).
        let update = update.clone();
        tauri::async_runtime::spawn_blocking(move || update.install(bytes))
            .await
            .map_err(|e| e.to_string())?
            .map_err(|e| e.to_string())
    }
    .await;

    if let Err(message) = installed {
        // Bring LangBot back if this update took it down.
        if was_running && record.is_some() {
            if lbctl::call(app, "start", &lbctl::dir_args("start")).await.is_ok() {
                *state.starting_since.lock().unwrap() = Some(Instant::now());
            }
        }
        *state.busy.lock().unwrap() = None;
        let _ = app.emit("status", crate::compute_status(app, &state));
        return Err(message);
    }

    // macOS: the new bundle is in place. LangBot is already stopped, so the
    // exit handler has nothing left to do.
    emit_progress(app, "restarting", version, size, Some(size), None);
    state.stopped_for_exit.store(true, Ordering::SeqCst);
    relaunch(app);
    Ok(())
}

/// Starts the updated app once this process is gone. `AppHandle::restart`
/// would start the new process while this one is still alive, which the
/// single-instance guard can mistake for a second launch.
#[cfg(target_os = "macos")]
fn relaunch(app: &AppHandle) {
    use std::os::unix::process::CommandExt;
    use std::process::{Command, Stdio};
    let Some(bundle) = std::env::current_exe().ok().as_deref().and_then(bundle_of) else {
        app.restart();
    };
    // `$0` is this process id, `$1` the bundle. The helper gets its own
    // process group so it outlives this process.
    let spawned = Command::new("/bin/sh")
        .arg("-c")
        .arg(r#"while kill -0 "$0" 2>/dev/null; do sleep 0.2; done; exec /usr/bin/open "$1""#)
        .arg(std::process::id().to_string())
        .arg(&bundle)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .process_group(0)
        .spawn();
    if spawned.is_err() {
        app.restart();
    }
    app.exit(0);
}

#[cfg(not(target_os = "macos"))]
fn relaunch(app: &AppHandle) {
    app.restart();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loopback_manifest_urls() {
        assert!(is_loopback_url("http://127.0.0.1:8765/updater.json"));
        assert!(is_loopback_url("http://localhost/updater.json"));
        assert!(is_loopback_url("http://[::1]:8765/updater.json"));
        assert!(!is_loopback_url("https://download.langbot.app/desktop/updater.json"));
        assert!(!is_loopback_url("https://127.0.0.1.example.com/updater.json"));
        assert!(!is_loopback_url("updater.json"));
    }

    #[test]
    fn release_tags_compare_numerically() {
        assert!(newer("v4.12.2", "v4.12.1"));
        assert!(newer("v4.12.10", "v4.12.9"));
        assert!(newer("v5.0.0", "v4.99.99"));
        assert!(newer("4.13.0", "v4.12.9"));
        assert!(!newer("v4.12.2", "v4.12.2"));
        assert!(!newer("v4.12.1", "v4.12.2"));
        // Not plain dotted numbers: only "different" is knowable.
        assert!(newer("v4.13.0-beta.1", "v4.12.2"));
        assert!(!newer("v4.13.0-beta.1", "v4.13.0-beta.1"));
    }

    #[test]
    fn bundle_path_from_executable() {
        assert_eq!(
            bundle_of(Path::new("/Applications/LangBot.app/Contents/MacOS/langbot-desktop")),
            Some(PathBuf::from("/Applications/LangBot.app"))
        );
        assert_eq!(bundle_of(Path::new("/usr/local/bin/langbot-desktop")), None);
        assert_eq!(bundle_of(Path::new("/a/b/target/release/langbot-desktop")), None);
    }
}
