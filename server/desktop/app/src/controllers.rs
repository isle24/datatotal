use crate::AppState;
use serde_json::{json, Value};
use tauri::{ipc::Channel, Manager, State};
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_opener::OpenerExt;
use traffic_lens_core::{
    metrics::Snapshot,
    nas::{ApiRequest, Packet},
    storage::{History, Profile},
    Result,
};

#[tauri::command]
pub fn local_snapshot(state: State<AppState>, processes: bool) -> Snapshot {
    state.monitor.snapshot(processes)
}
#[tauri::command]
pub async fn local_history(
    state: State<'_, AppState>,
    start: i64,
    end: i64,
    interface: String,
    bucket: i64,
) -> Result<History> {
    let monitor = state.monitor.clone();
    tauri::async_runtime::spawn_blocking(move || {
        monitor
            .store
            .lock()
            .unwrap()
            .history(start, end, &interface, bucket)
    })
    .await
    .map_err(|e| e.to_string())?
}
#[tauri::command]
pub async fn export_history_csv(app: tauri::AppHandle, csv: String) -> Result<bool> {
    if csv.len() > 1_048_576 || !csv.starts_with("\u{feff}时间,") {
        return Err("无效的流量明细".into());
    }
    tauri::async_runtime::spawn_blocking(move || {
        let Some(file) = app
            .dialog()
            .file()
            .set_file_name("Traffic-Lens.csv")
            .add_filter("CSV", &["csv"])
            .blocking_save_file()
        else {
            return Ok(false);
        };
        let path = file.into_path().map_err(|_| "请选择本机文件".to_string())?;
        if !path
            .extension()
            .and_then(|ext| ext.to_str())
            .is_some_and(|ext| ext.eq_ignore_ascii_case("csv"))
        {
            return Err("请使用 .csv 文件扩展名".into());
        }
        std::fs::write(path, csv).map_err(|e| format!("保存失败，{e}"))?;
        Ok(true)
    })
    .await
    .map_err(|e| e.to_string())?
}
#[tauri::command]
pub fn desktop_config(state: State<AppState>) -> Result<Value> {
    let db = state.monitor.store.lock().unwrap();
    let layouts: serde_json::Map<String, Value> = db
        .profiles()?
        .into_iter()
        .map(|p| Ok((p.id.clone(), json!(db.nas_layout(&p.id)?))))
        .collect::<Result<_>>()?;
    let check_updates = db.setting("checkUpdates")?.unwrap_or(json!(true));
    Ok(
        json!({"version":env!("CARGO_PKG_VERSION"),"profiles":db.profiles()?,"layouts":layouts,"checkUpdates":check_updates,"connected":state.nas.connected(),"closeToTray":db.setting("closeToTray")?.unwrap_or(json!(true)),"retentionDays":db.setting("retentionDays")?.unwrap_or(json!(30)),"interface":db.setting("interface")?.unwrap_or(json!(""))}),
    )
}
#[tauri::command]
pub fn set_preference(state: State<AppState>, key: String, value: Value) -> Result<()> {
    let valid = match key.as_str() {
        "closeToTray" | "checkUpdates" => value.is_boolean(),
        "retentionDays" => value.as_u64().is_some_and(|v| (1..=365).contains(&v)),
        "interface" => value.as_str().is_some_and(|v| v.len() <= 256),
        _ => false,
    };
    if !valid {
        return Err("不支持的设置或取值".into());
    }
    state
        .monitor
        .store
        .lock()
        .unwrap()
        .set_setting(&key, &value)
}
#[tauri::command]
pub async fn clear_local_history(state: State<'_, AppState>) -> Result<()> {
    let monitor = state.monitor.clone();
    tauri::async_runtime::spawn_blocking(move || monitor.clear_history())
        .await
        .map_err(|e| e.to_string())?
}
#[tauri::command]
pub fn save_profile(
    state: State<AppState>,
    id: Option<String>,
    name: String,
    url: String,
) -> Result<Profile> {
    state
        .monitor
        .store
        .lock()
        .unwrap()
        .save_profile(id.as_deref(), &name, &url, |id| {
            traffic_lens_core::nas::forget_password(id)?;
            state.nas.disconnect(id);
            Ok(())
        })
}
#[tauri::command]
pub fn delete_profile(state: State<AppState>, id: String) -> Result<()> {
    state.nas.disconnect(&id);
    traffic_lens_core::nas::forget_password(&id)?;
    state.monitor.store.lock().unwrap().delete_profile(&id)
}
#[tauri::command]
pub async fn nas_login(
    state: State<'_, AppState>,
    id: String,
    password: Option<String>,
    remember: bool,
) -> Result<()> {
    let profile = state.monitor.store.lock().unwrap().profile(&id)?;
    state.nas.login(profile, password, remember).await
}
#[tauri::command]
pub async fn nas_logout(state: State<'_, AppState>, id: String) -> Result<()> {
    state.nas.logout(&id).await
}
#[tauri::command]
pub fn nas_disconnect(state: State<AppState>, id: String) {
    state.nas.disconnect(&id);
}
#[tauri::command]
pub fn nas_pause(state: State<AppState>, id: String) {
    state.nas.pause(&id);
}

#[tauri::command]
pub async fn local_ai_settings(state: State<'_, AppState>) -> Result<Value> {
    let ai = state.ai.clone();
    tauri::async_runtime::spawn_blocking(move || ai.public_settings())
        .await
        .map_err(|e| e.to_string())?
}
#[tauri::command]
pub async fn local_ai_save(
    state: State<'_, AppState>,
    settings: traffic_lens_core::ai::AiSettings,
    api_key: Option<String>,
    clear_key: bool,
) -> Result<Value> {
    let ai = state.ai.clone();
    tauri::async_runtime::spawn_blocking(move || ai.save_settings(settings, api_key, clear_key))
        .await
        .map_err(|e| e.to_string())?
}
#[tauri::command]
pub async fn local_ai_models(state: State<'_, AppState>) -> Result<Vec<String>> {
    state.ai.models().await
}
#[tauri::command]
pub async fn local_ai_test(state: State<'_, AppState>) -> Result<()> {
    state.ai.test().await
}
#[tauri::command]
pub fn local_ai_proposal(state: State<AppState>) -> Result<Value> {
    Ok(state
        .monitor
        .store
        .lock()
        .unwrap()
        .setting("localAiProposal")?
        .unwrap_or(Value::Null))
}
#[tauri::command]
pub fn local_ai_apply(state: State<AppState>, id: String) -> Result<()> {
    state
        .monitor
        .store
        .lock()
        .unwrap()
        .ai_apply_preferences(&id)
}
#[tauri::command]
pub async fn local_ai_chat(
    state: State<'_, AppState>,
    request: traffic_lens_core::ai::ChatRequest,
    on_packet: Channel<traffic_lens_core::ai::AiPacket>,
) -> Result<String> {
    state
        .ai
        .chat(request, move |packet| {
            on_packet.send(packet).map_err(|_| "AI 页面已关闭".into())
        })
        .await
}
#[tauri::command]
pub fn local_ai_cancel(state: State<AppState>, id: String) {
    state.ai.cancel(&id);
}
#[tauri::command]
pub async fn local_ai_chats(state: State<'_, AppState>) -> Result<Value> {
    let monitor = state.monitor.clone();
    tauri::async_runtime::spawn_blocking(move || {
        monitor.store.lock().unwrap().chats().map(|v| json!(v))
    })
    .await
    .map_err(|e| e.to_string())?
}
#[tauri::command]
pub async fn local_ai_messages(
    state: State<'_, AppState>,
    id: String,
    before: Option<i64>,
) -> Result<Value> {
    let monitor = state.monitor.clone();
    tauri::async_runtime::spawn_blocking(move || {
        monitor
            .store
            .lock()
            .unwrap()
            .chat_messages(&id, before)
            .map(|v| json!(v))
    })
    .await
    .map_err(|e| e.to_string())?
}
#[tauri::command]
pub async fn local_ai_delete(state: State<'_, AppState>, id: String) -> Result<()> {
    let ai = state.ai.clone();
    tauri::async_runtime::spawn_blocking(move || ai.delete_chat(&id))
        .await
        .map_err(|e| e.to_string())?
}
#[tauri::command]
pub async fn nas_request(
    state: State<'_, AppState>,
    request: ApiRequest,
    on_packet: Channel<Packet>,
) -> Result<()> {
    state
        .nas
        .request(request, move |packet| {
            on_packet.send(packet).map_err(|_| "页面已关闭".into())
        })
        .await
}
#[tauri::command]
pub fn nas_cancel(state: State<AppState>, id: String) {
    state.nas.cancel(&id);
}
#[tauri::command]
pub fn open_external(app: tauri::AppHandle, url: String) -> Result<()> {
    let parsed =
        traffic_lens_core::nas::endpoint(&url.split('/').take(3).collect::<Vec<_>>().join("/"))?;
    if !["http", "https"].contains(&parsed.scheme()) {
        return Err("不允许的链接".into());
    }
    app.opener()
        .open_url(url, None::<&str>)
        .map_err(|e| e.to_string())
}
#[tauri::command]
pub fn open_directory(app: tauri::AppHandle, kind: String) -> Result<()> {
    let path = match kind.as_str() {
        "data" => app.path().app_data_dir(),
        "logs" => app.path().app_log_dir(),
        _ => return Err("不支持的目录".into()),
    }
    .map_err(|e| e.to_string())?;
    std::fs::create_dir_all(&path).map_err(|e| e.to_string())?;
    app.opener()
        .open_path(path.to_string_lossy().into_owned(), None::<&str>)
        .map_err(|e| e.to_string())
}
#[tauri::command]
pub fn quit_app(app: tauri::AppHandle) {
    app.exit(0);
}
