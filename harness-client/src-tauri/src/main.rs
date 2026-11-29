#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod history;

use tauri::Manager;

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .setup(|app| {
            app.manage(history::HistoryPath(app.path().app_local_data_dir()?));
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![history::chat_history])
        .run(tauri::generate_context!())
        .expect("failed to start LangBot Harness");
}
