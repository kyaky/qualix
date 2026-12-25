#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::env;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use tauri::menu::{Menu, MenuBuilder, MenuItem, SubmenuBuilder};
use tauri::{AppHandle, Manager, RunEvent, WebviewUrl, WebviewWindowBuilder, Wry};
use url::Url;

struct ShellState(Mutex<Shell>);

struct Shell {
    child: Option<Child>,
    project: PathBuf,
    port: u16,
    backend: Backend,
    src: PathBuf,
    recent: Vec<PathBuf>,
}

#[derive(Clone)]
enum Backend {
    Sidecar(PathBuf),
    Python { python: String },
}

impl Backend {
    fn label(&self) -> String {
        match self {
            Backend::Sidecar(path) => format!("frozen sidecar {}", path.display()),
            Backend::Python { python } => format!("python {python} -m qualix.cli"),
        }
    }
}

fn boxed_error(message: String) -> Box<dyn std::error::Error> {
    Box::new(std::io::Error::new(std::io::ErrorKind::Other, message))
}

fn show_error(title: &str, message: impl AsRef<str>) {
    let _ = rfd::MessageDialog::new()
        .set_title(title)
        .set_description(message.as_ref())
        .set_level(rfd::MessageLevel::Error)
        .show();
}

fn find_repo_root() -> PathBuf {
    let mut starts: Vec<PathBuf> = Vec::new();
    if let Ok(cwd) = env::current_dir() {
        starts.push(cwd);
    }
    if let Ok(exe) = env::current_exe() {
        if let Some(parent) = exe.parent() {
            starts.push(parent.to_path_buf());
        }
    }
    for start in starts {
        for dir in start.ancestors() {
            if dir.join("src").join("qualix").join("web").join("app.py").is_file() {
                return dir.to_path_buf();
            }
        }
    }
    env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

fn python_command() -> String {
    if let Ok(value) = env::var("QUALIX_PYTHON") {
        if !value.trim().is_empty() {
            return value;
        }
    }
    if cfg!(windows) { "python".to_string() } else { "python3".to_string() }
}

fn resolve_src(repo: &Path) -> PathBuf {
    if let Ok(value) = env::var("QUALIX_SRC") {
        if !value.trim().is_empty() {
            return PathBuf::from(value);
        }
    }
    repo.join("src")
}

fn sidecar_candidates(repo: &Path, resource_dir: Option<&Path>) -> Vec<PathBuf> {
    let exe_name = if cfg!(windows) { "qualix-engine.exe" } else { "qualix-engine" };
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(value) = env::var("QUALIX_SIDECAR") {
        if !value.trim().is_empty() {
            candidates.push(PathBuf::from(value));
        }
    }
    if let Some(res) = resource_dir {
        candidates.push(res.join("resources").join(exe_name));
        candidates.push(res.join(exe_name));
        candidates.push(res.join("qualix-engine").join(exe_name));
    }
    if let Ok(exe) = env::current_exe() {
        if let Some(dir) = exe.parent() {
            candidates.push(dir.join(exe_name));
            candidates.push(dir.join("resources").join(exe_name));
            if let Some(parent) = dir.parent() {
                candidates.push(parent.join("Resources").join(exe_name));
                candidates.push(parent.join("resources").join(exe_name));
            }
        }
    }
    candidates.push(repo.join("desktop").join("src-tauri").join("resources").join(exe_name));
    candidates.push(repo.join("desktop").join("sidecar-dist").join(exe_name));
    candidates
}

fn find_sidecar(repo: &Path, resource_dir: Option<&Path>) -> Option<PathBuf> {
    if let Ok(value) = env::var("QUALIX_SIDECAR") {
        if !value.trim().is_empty() {
            return Some(PathBuf::from(value));
        }
    }
    sidecar_candidates(repo, resource_dir)
        .into_iter()
        .find(|path| path.is_file())
}

fn resolve_initial_project(repo: &Path, app: &tauri::App) -> PathBuf {
    let candidate = if let Ok(value) = env::var("QUALIX_PROJECT") {
        if value.trim().is_empty() { None } else { Some(PathBuf::from(value)) }
    } else {
        env::args()
            .skip(1)
            .find(|arg| !arg.starts_with('-'))
            .map(PathBuf::from)
    };
    let path = candidate.unwrap_or_else(|| {
        let repo_demo = repo.join("demo.qlx");
        let repo_source = repo.join("src").join("qualix").join("web").join("app.py");
        if repo_demo.is_file() && repo_source.is_file() {
            return repo_demo;
        }
        let base = app
            .path()
            .document_dir()
            .or_else(|_| app.path().app_data_dir())
            .unwrap_or_else(|_| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
        base.join("qualix").join("study.qlx")
    });
    std::path::absolute(&path).unwrap_or(path)
}

fn pick_port() -> Result<u16, String> {
    if let Ok(value) = env::var("QUALIX_PORT") {
        if let Ok(port) = value.trim().parse::<u16>() {
            if port > 0 {
                return Ok(port);
            }
        }
    }
    let listener = TcpListener::bind(("127.0.0.1", 0))
        .map_err(|err| format!("cannot bind localhost port: {err}"))?;
    let port = listener
        .local_addr()
        .map_err(|err| format!("cannot inspect localhost port: {err}"))?
        .port();
    drop(listener);
    Ok(port)
}

fn configure_backend_command(cmd: &mut Command, src: &Path) {
    cmd.env("PYTHONUNBUFFERED", "1")
        .stdin(Stdio::null())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit());
    if src.is_dir() {
        cmd.env("PYTHONPATH", src);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        if env::var_os("QUALIX_DESKTOP_SHOW_CONSOLE").is_none() {
            cmd.creation_flags(CREATE_NO_WINDOW);
        }
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
}

fn backend_command(backend: &Backend, src: &Path) -> Command {
    let mut cmd = match backend {
        Backend::Sidecar(path) => Command::new(path),
        Backend::Python { python } => {
            let mut c = Command::new(python);
            c.args(["-m", "qualix.cli"]);
            c
        }
    };
    configure_backend_command(&mut cmd, src);
    cmd
}

fn ensure_project(backend: &Backend, src: &Path, project: &Path) -> Result<(), String> {
    if project.is_file() {
        return Ok(());
    }
    if let Some(parent) = project.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|err| format!("cannot create project folder {}: {err}", parent.display()))?;
    }
    let mut cmd = backend_command(backend, src);
    cmd.args(["init"]).arg(project).args(["--title", "Qualix"]);
    let status = cmd
        .status()
        .map_err(|err| format!("cannot run backend ({}): {err}", backend.label()))?;
    if !status.success() {
        return Err(format!("qualix project init failed with {status}"));
    }
    Ok(())
}


fn is_nvp_project(path: &Path) -> bool {
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    matches!(ext.as_str(), "nvp" | "nvp15" | "nvpx")
}

fn nvp_converted_target(source: &Path) -> PathBuf {
    let parent = source.parent().map(Path::to_path_buf).unwrap_or_else(|| PathBuf::from("."));
    let stem = source
        .file_stem()
        .and_then(|s| s.to_str())
        .filter(|s| !s.trim().is_empty())
        .unwrap_or("NVivo project");
    let mut candidate = parent.join(format!("{stem}.qlx"));
    let mut n = 2;
    while candidate.exists() {
        candidate = parent.join(format!("{stem} (imported {n}).qlx"));
        n += 1;
    }
    candidate
}

fn truncate_utf8(text: &str, max_chars: usize) -> String {
    if text.chars().count() <= max_chars {
        return text.to_string();
    }
    let mut out: String = text.chars().take(max_chars).collect();
    out.push_str("...");
    out
}

fn fill_template(template: &str, vars: &[(&str, String)]) -> String {
    let mut out = template.to_string();
    for (name, value) in vars {
        out = out.replace(&format!("{{{name}}}"), value);
    }
    out
}

fn import_summary(locale: &str, stdout: &str, target: &Path) -> String {
    let target_text = target.display().to_string();
    let Ok(report) = serde_json::from_str::<serde_json::Value>(stdout.trim()) else {
        let template = menu_text_for(locale, "menu.importSummaryMinimal",
            "Conversion complete.\nSaved as {target}");
        return fill_template(&template, &[("target", target_text)]);
    };
    let num = |value: Option<&serde_json::Value>| -> String {
        value.and_then(|v| v.as_i64()).unwrap_or(0).to_string()
    };
    let compat = report.get("compatibility");
    let status = compat.and_then(|v| v.get("status")).and_then(|v| v.as_str())
        .unwrap_or("partial");
    let metadata = compat.and_then(|v| v.get("metadata_only"));
    let template = menu_text_for(locale, "menu.importSummaryBody",
        "Imported {items} items, {sources} sources and {references} references.\nMedia originals extracted: {media_extracted}; skipped: {media_skipped}.\nMetadata-only queries: {queries}; matrices: {matrices}; dynamic sets: {dynamic_sets}.\nSkipped references: {skipped_references}.\nCompatibility: {status}.\nSaved as {target}");
    fill_template(&template, &[
        ("items", num(report.get("items"))),
        ("sources", num(report.get("sources"))),
        ("references", num(report.get("coding_references"))),
        ("media_extracted", num(report.get("media_extracted"))),
        ("media_skipped", num(report.get("media_skipped"))),
        ("queries", num(metadata.and_then(|m| m.get("queries")))),
        ("matrices", num(metadata.and_then(|m| m.get("matrices")))),
        ("dynamic_sets", num(metadata.and_then(|m| m.get("dynamic_sets")))),
        ("skipped_references", num(report.get("skipped_references"))),
        ("status", status.to_string()),
        ("target", target_text),
    ])
}

fn import_nvp_project(backend: &Backend, src: &Path, source: &Path,
                      locale: &str) -> Result<PathBuf, String> {
    // Format gating/experimental flags and runtime availability live in the
    // Python adapter, which returns actionable errors for .nvpx.
    let target = nvp_converted_target(source);
    let mut cmd = backend_command(backend, src);
    cmd.arg("--project")
        .arg(&target)
        .arg("--json")
        .arg("import-nvivo")
        .arg(source);
    let output = cmd
        .output()
        .map_err(|err| format!("cannot run backend for NVivo import ({}): {err}", backend.label()))?;
    if !output.status.success() || !target.is_file() {
        let _ = std::fs::remove_file(&target);
        let _ = std::fs::remove_file(format!("{}-wal", target.display()));
        let _ = std::fs::remove_file(format!("{}-shm", target.display()));
        let stderr = String::from_utf8_lossy(&output.stderr);
        let stdout = String::from_utf8_lossy(&output.stdout);
        let detail = if !stderr.trim().is_empty() { stderr } else { stdout };
        let detail = truncate_utf8(detail.trim(), 700);
        return Err(format!(
            "could not load NVivo project {}: {}",
            source.display(),
            if detail.trim().is_empty() { "import failed".to_string() } else { detail }
        ));
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    let summary = import_summary(locale, &stdout, &target);
    let title = menu_text_for(locale, "menu.importSummaryTitle", "Conversion complete");
    let _ = rfd::MessageDialog::new()
        .set_title(&title)
        .set_description(&summary)
        .set_level(rfd::MessageLevel::Info)
        .show();
    Ok(target)
}

fn prepare_project(backend: &Backend, src: &Path, project: &Path,
                   locale: &str) -> Result<PathBuf, String> {
    if is_nvp_project(project) {
        if !project.is_file() {
            return Err(format!("NVivo project not found: {}", project.display()));
        }
        return import_nvp_project(backend, src, project, locale);
    }
    ensure_project(backend, src, project)?;
    Ok(project.to_path_buf())
}

fn spawn_backend(backend: &Backend, src: &Path, project: &Path, port: u16) -> Result<Child, String> {
    let mut cmd = backend_command(backend, src);
    cmd.args(["--project"])
        .arg(project)
        .args(["serve", "--host", "127.0.0.1", "--port", &port.to_string()]);
    cmd.spawn()
        .map_err(|err| format!("cannot start backend ({}): {err}", backend.label()))
}

fn backend_ready(port: u16) -> bool {
    let addr = format!("127.0.0.1:{port}");
    let Ok(mut stream) = TcpStream::connect_timeout(
        &addr.parse().unwrap(), Duration::from_millis(400)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(800)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(800)));
    if stream
        .write_all(
            b"GET /api/v1/version HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n",
        )
        .is_err()
    {
        return false;
    }
    let mut response = String::new();
    let _ = stream.read_to_string(&mut response);
    response.starts_with("HTTP/1.1 200") || response.starts_with("HTTP/1.0 200")
}

fn wait_backend(child: &mut Child, port: u16, timeout: Duration) -> Result<(), String> {
    let started = Instant::now();
    loop {
        if let Ok(Some(status)) = child.try_wait() {
            return Err(format!("qualix backend exited early ({status})"));
        }
        if backend_ready(port) {
            return Ok(());
        }
        if started.elapsed() >= timeout {
            return Err(format!(
                "qualix backend did not become ready on 127.0.0.1:{port} within {}s",
                timeout.as_secs()
            ));
        }
        std::thread::sleep(Duration::from_millis(80));
    }
}

fn terminate_child(child: &mut Child) {
    #[cfg(windows)]
    {
        // PyInstaller one-file binaries run a bootloader parent plus a child
        // process; taskkill /T terminates the whole tree so no orphan server
        // keeps the project lock or port alive after the desktop exits.
        let pid = child.id().to_string();
        let _ = Command::new("taskkill")
            .args(["/PID", &pid, "/T", "/F"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(unix)]
    {
        let _ = Command::new("kill")
            .args(["-TERM", &format!("-{}", child.id())])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        std::thread::sleep(Duration::from_millis(120));
    }
    let _ = child.kill();
    let _ = child.wait();
}

fn stop_backend(state: &ShellState) {
    let mut guard = state.0.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    if let Some(mut child) = guard.child.take() {
        terminate_child(&mut child);
    }
}

fn recent_file(app: &AppHandle) -> Option<PathBuf> {
    app.path().app_data_dir().ok().map(|dir| dir.join("recent_projects.json"))
}

fn preferences_file(app: &AppHandle) -> Option<PathBuf> {
    if let Ok(value) = env::var("QUALIX_PREFERENCES_PATH") {
        if !value.trim().is_empty() {
            return Some(PathBuf::from(value));
        }
    }
    app.path().app_data_dir().ok().map(|dir| dir.join("preferences.json"))
}

fn ui_locale(app: &AppHandle) -> String {
    let Some(path) = preferences_file(app) else { return "en".to_string(); };
    let Ok(text) = std::fs::read_to_string(&path) else { return "en".to_string(); };
    let Ok(value) = serde_json::from_str::<serde_json::Value>(&text) else { return "en".to_string(); };
    match value.get("locale").and_then(|v| v.as_str()) {
        Some("zh-CN") => "zh-CN".to_string(),
        _ => "en".to_string(),
    }
}

static MENU_CATALOG_EN: OnceLock<serde_json::Value> = OnceLock::new();
static MENU_CATALOG_ZH: OnceLock<serde_json::Value> = OnceLock::new();

fn menu_catalog(locale: &str) -> &'static serde_json::Value {
    if locale == "zh-CN" {
        MENU_CATALOG_ZH.get_or_init(|| {
            serde_json::from_str(include_str!(
                "../../../src/qualix/web/static/i18n/zh-CN.json"
            )).unwrap_or_else(|_| serde_json::json!({}))
        })
    } else {
        MENU_CATALOG_EN.get_or_init(|| {
            serde_json::from_str(include_str!(
                "../../../src/qualix/web/static/i18n/en.json"
            )).unwrap_or_else(|_| serde_json::json!({}))
        })
    }
}

fn menu_text_for(locale: &str, key: &str, fallback: &str) -> String {
    menu_catalog(locale)
        .get(key)
        .and_then(|value| value.as_str())
        .map(str::to_string)
        .unwrap_or_else(|| fallback.to_string())
}

fn menu_text(app: &AppHandle, key: &str, fallback: &str) -> String {
    menu_text_for(&ui_locale(app), key, fallback)
}

fn load_recent(app: &AppHandle) -> Vec<PathBuf> {
    let Some(path) = recent_file(app) else { return Vec::new(); };
    let Ok(text) = std::fs::read_to_string(&path) else { return Vec::new(); };
    let Ok(values) = serde_json::from_str::<Vec<String>>(&text) else { return Vec::new(); };
    values.into_iter()
        .map(PathBuf::from)
        .filter(|path| path.is_file())
        .take(8)
        .collect()
}

fn save_recent(app: &AppHandle, recent: &[PathBuf]) {
    let Some(path) = recent_file(app) else { return; };
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let values: Vec<String> = recent.iter().map(|p| p.to_string_lossy().to_string()).collect();
    if let Ok(text) = serde_json::to_string_pretty(&values) {
        let _ = std::fs::write(path, text);
    }
}

fn push_recent(recent: &mut Vec<PathBuf>, project: &Path) {
    recent.retain(|p| p != project);
    recent.insert(0, project.to_path_buf());
    recent.truncate(8);
}

fn recent_label(path: &Path) -> String {
    let name = path.file_name().map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| path.display().to_string());
    match path.parent() {
        Some(parent) => format!("{name}  —  {}", parent.display()),
        None => name,
    }
}

fn build_menu(app: &AppHandle, recent: &[PathBuf]) -> tauri::Result<Menu<Wry>> {
    let locale = ui_locale(app);
    let text = |key: &str, fallback: &str| menu_text_for(&locale, key, fallback);
    let open = MenuItem::with_id(
        app, "open_project", text("menu.openProject", "Open Project…"),
        true, Some("CmdOrCtrl+O"))?;
    let newp = MenuItem::with_id(
        app, "new_project", text("menu.newProject", "New Project…"),
        true, Some("CmdOrCtrl+N"))?;
    let mut recent_builder = SubmenuBuilder::new(app, text("menu.openRecent", "Open Recent"));
    if recent.is_empty() {
        recent_builder = recent_builder.item(
            &MenuItem::with_id(
                app, "recent_none", text("menu.noRecent", "No recent projects"),
                false, None::<&str>)?,
        );
    } else {
        for (index, path) in recent.iter().enumerate() {
            let item = MenuItem::with_id(
                app,
                format!("recent:{index}"),
                recent_label(path),
                true,
                None::<&str>,
            )?;
            recent_builder = recent_builder.item(&item);
        }
    }
    let recent_menu = recent_builder.build()?;
    let file_menu = SubmenuBuilder::new(app, text("menu.file", "File"))
        .item(&open)
        .item(&newp)
        .item(&recent_menu)
        .separator()
        .quit_with_text(text("menu.quit", "Quit"))
        .build()?;
    let edit_menu = SubmenuBuilder::new(app, text("menu.edit", "Edit"))
        .cut_with_text(text("menu.cut", "Cut"))
        .copy_with_text(text("menu.copy", "Copy"))
        .paste_with_text(text("menu.paste", "Paste"))
        .select_all_with_text(text("menu.selectAll", "Select All"))
        .build()?;
    let reload = MenuItem::with_id(
        app, "reload_page", text("menu.reload", "Reload"), true, Some("CmdOrCtrl+R"))?;
    let view_menu = SubmenuBuilder::new(app, text("menu.view", "View"))
        .item(&reload)
        .separator()
        .minimize_with_text(text("menu.minimize", "Minimize"))
        .maximize_with_text(text("menu.maximize", "Maximize"))
        .separator()
        .fullscreen_with_text(text("menu.fullscreen", "Toggle Full Screen"))
        .build()?;
    let about = MenuItem::with_id(
        app, "about_app", text("menu.about", "About Qualix"), true, None::<&str>)?;
    let help_menu = SubmenuBuilder::new(app, text("menu.help", "Help"))
        .item(&about)
        .build()?;
    MenuBuilder::new(app)
        .item(&file_menu)
        .item(&edit_menu)
        .item(&view_menu)
        .item(&help_menu)
        .build()
}

fn switch_project(app: &AppHandle, project: PathBuf, create_if_missing: bool) -> Result<(), String> {
    let project = std::path::absolute(&project).unwrap_or(project);
    eprintln!("qualix desktop: switching project to {}", project.display());
    if !create_if_missing && !project.is_file() {
        return Err(format!("project not found: {}", project.display()));
    }
    let state = app.state::<ShellState>();
    let mut shell = state.0.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    let backend = shell.backend.clone();
    let src = shell.src.clone();
    let project = if is_nvp_project(&project) {
        import_nvp_project(&backend, &src, &project, &ui_locale(app))?
    } else {
        ensure_project(&backend, &src, &project)?;
        project
    };
    let port = pick_port()?;
    let mut new_child = spawn_backend(&backend, &src, &project, port)?;
    eprintln!("qualix desktop: spawned engine pid {} on port {port}", new_child.id());
    if let Err(err) = wait_backend(&mut new_child, port, Duration::from_secs(25)) {
        terminate_child(&mut new_child);
        return Err(err);
    }
    if let Some(mut old_child) = shell.child.take() {
        terminate_child(&mut old_child);
    }
    shell.child = Some(new_child);
    shell.project = project.clone();
    shell.port = port;
    push_recent(&mut shell.recent, &project);
    let recent = shell.recent.clone();
    drop(shell);
    save_recent(app, &recent);
    if let Ok(menu) = build_menu(app, &recent) {
        let _ = app.set_menu(menu);
    }
    let url_text = format!("http://127.0.0.1:{port}/app/");
    let url = Url::parse(&url_text).map_err(|err| format!("invalid backend URL: {err}"))?;
    if let Some(window) = app.get_webview_window("main") {
        window.navigate(url).map_err(|err| format!("cannot navigate window: {err}"))?;
    }
    Ok(())
}

fn current_project_dir(app: &AppHandle) -> Option<PathBuf> {
    let state = app.state::<ShellState>();
    let shell = state.0.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    shell.project.parent().map(|parent| parent.to_path_buf())
}

fn prompt_open_project(app: &AppHandle) {
    let mut dialog = rfd::FileDialog::new()
        .set_title(menu_text(app, "menu.openDialogTitle", "Open Qualix or NVivo project"))
        .add_filter(menu_text(app, "menu.filterQualix", "Qualix project"), &["qlx"])
        .add_filter(menu_text(app, "menu.filterNative", "Native project"), &["nvp", "nvp15", "nvpx"]);
    if let Some(dir) = current_project_dir(app) {
        dialog = dialog.set_directory(dir);
    }
    let Some(path) = dialog.pick_file() else {
        return;
    };
    if let Err(err) = switch_project(app, path, false) {
        show_error(&menu_text(app, "menu.errorOpen", "Could not open project"), err);
    }
}

fn prompt_new_project(app: &AppHandle) {
    let mut dialog = rfd::FileDialog::new()
        .set_title(menu_text(app, "menu.newDialogTitle", "New Qualix project"))
        .set_file_name("study.qlx")
        .add_filter(menu_text(app, "menu.filterQualix", "Qualix project"), &["qlx"]);
    if let Some(dir) = current_project_dir(app) {
        dialog = dialog.set_directory(dir);
    }
    let Some(mut path) = dialog.save_file() else {
        return;
    };
    if path.extension().is_none() {
        path.set_extension("qlx");
    }
    if let Err(err) = switch_project(app, path, true) {
        show_error(&menu_text(app, "menu.errorNew", "Could not create project"), err);
    }
}

fn handle_menu_event(app: &AppHandle, event: tauri::menu::MenuEvent) {
    let id = event.id().as_ref().to_string();
    eprintln!("qualix desktop: menu event {id}");
    match id.as_str() {
        "open_project" => prompt_open_project(app),
        "new_project" => prompt_new_project(app),
        "reload_page" => {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.eval("window.location.reload()");
            }
        }
        "about_app" => {
            let body = menu_text(
                app, "menu.aboutBody",
                "Qualix desktop shell\nLocal-first qualitative data analysis workbench\nTauri 2 + local Python engine");
            let _ = rfd::MessageDialog::new()
                .set_title("Qualix")
                .set_description(body)
                .set_level(rfd::MessageLevel::Info)
                .show();
        }
        other if other.starts_with("recent:") => {
            if let Ok(index) = other[7..].parse::<usize>() {
                let path = {
                    let state = app.state::<ShellState>();
                    let shell = state.0.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
                    shell.recent.get(index).cloned()
                };
                if let Some(path) = path {
                    if let Err(err) = switch_project(app, path, false) {
                        eprintln!("qualix desktop: recent project failed: {err}");
                        show_error(&menu_text(app, "menu.errorRecent", "Could not open recent project"), err);
                    }
                }
            }
        }
        _ => {}
    }
}

fn main() {
    let repo = find_repo_root();
    let python_fallback = python_command();

    let app = tauri::Builder::default()
        .setup(move |app| {
            let src = resolve_src(&repo);
            let resource_dir = app.path().resource_dir().ok();
            let backend = match find_sidecar(&repo, resource_dir.as_deref()) {
                Some(path) => Backend::Sidecar(path),
                None => Backend::Python { python: python_fallback.clone() },
            };
            let project = resolve_initial_project(&repo, app);
            let locale = ui_locale(app.handle());
            let project = prepare_project(&backend, &src, &project, &locale)
                .map_err(boxed_error)?;
            let port = pick_port().map_err(boxed_error)?;
            let mut child = spawn_backend(&backend, &src, &project, port)
                .map_err(boxed_error)?;
            if let Err(err) = wait_backend(&mut child, port, Duration::from_secs(25)) {
                terminate_child(&mut child);
                return Err(boxed_error(err));
            }

            let url_text = format!("http://127.0.0.1:{port}/app/");
            eprintln!(
                "qualix desktop: engine ready at {url_text} (project: {}, backend: {})",
                project.display(),
                backend.label()
            );
            let parsed = Url::parse(&url_text)
                .map_err(|err| boxed_error(format!("invalid backend URL: {err}")))?;
            let window = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(parsed))
                .title("Qualix")
                .inner_size(1440.0, 900.0)
                .min_inner_size(1024.0, 700.0)
                .center()
                .build();
            if let Err(err) = window {
                terminate_child(&mut child);
                return Err(Box::new(err));
            }

            let mut recent = load_recent(app.handle());
            push_recent(&mut recent, &project);
            save_recent(app.handle(), &recent);
            let menu = build_menu(app.handle(), &recent).map_err(Box::new)?;
            app.set_menu(menu)?;
            app.manage(ShellState(Mutex::new(Shell {
                child: Some(child),
                project,
                port,
                backend,
                src,
                recent,
            })));
            Ok(())
        })
        .on_menu_event(|app, event| handle_menu_event(app, event))
        .build(tauri::generate_context!())
        .expect("error while building qualix desktop");

    app.run(|app_handle, event| {
        if matches!(event, RunEvent::Exit) {
            if let Some(state) = app_handle.try_state::<ShellState>() {
                stop_backend(&state);
            }
        }
    });
}
