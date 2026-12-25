// The Beamos window and its menu bar icon. starter.py does the work; this shows its page and tells it to stop.
// The page gets no Tauri commands: none is registered, and there is no capability file.
mod update;

use std::{
    fs::{self, File},
    io::{BufRead, BufReader, Write},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{
        Mutex,
        atomic::{AtomicBool, Ordering},
    },
    thread,
};
use tauri::{
    ActivationPolicy, AppHandle, Manager, RunEvent, Url, WebviewUrl, WebviewWindowBuilder,
    image::Image,
    menu::{MenuBuilder, MenuItemBuilder},
    tray::TrayIconBuilder,
    webview::{NewWindowResponse, PageLoadEvent},
};

// Shows the Updates section, which the page may still be building.
const TO_UPDATES: &str = r"location.hash = '#/settings'; {
    let tries = 0;
    const timer = setInterval(() => {
        const title = document.getElementById('updates-title');
        if (title?.offsetParent) title.scrollIntoView();
        if (title?.offsetParent || ++tries > 50) clearInterval(timer);
    }, 100);
}";

#[derive(Default)]
struct Starter {
    child: Mutex<Option<Child>>,
    stdin: Mutex<Option<ChildStdin>>, // None once we quit
    to_updates: AtomicBool,           // where the next window goes
}

impl Starter {
    fn send(&self, line: &str) -> bool {
        self.stdin.lock().unwrap().as_mut().is_some_and(|stdin| writeln!(stdin, "{line}").is_ok())
    }
}

fn start(app: &AppHandle) -> Result<(), Box<dyn std::error::Error>> {
    let core = app.path().resource_dir()?.join("core");
    let logs = app.path().app_log_dir()?;
    fs::create_dir_all(&logs)?;
    let log = logs.join("beamos.log");
    let _ = fs::rename(&log, logs.join("beamos.old.log"));
    let mut child = Command::new(core.join("python/bin/python3.12"))
        .args(["-I", "-B"]) // only the packages in the app, and never write into it: that would break its signature
        .arg(core.join("desktop/starter.py"))
        .arg(app.path().app_data_dir()?)
        .env("BEAMOS_NODE", core.join("node"))
        // The file of macOS, which Python would use, lacks some roots that common sites need.
        .env("SSL_CERT_FILE", core.join("python/lib/python3.12/site-packages/certifi/cacert.pem"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(File::create(log)?)
        .spawn()?;
    let lines = BufReader::new(child.stdout.take().unwrap()).lines();
    let starter = app.state::<Starter>();
    *starter.stdin.lock().unwrap() = child.stdin.take();
    *starter.child.lock().unwrap() = Some(child);
    let app = app.clone();
    thread::spawn(move || {
        // The address in a line signs in whoever opens it: never print or log a line.
        for line in lines.map_while(Result::ok) {
            let message: serde_json::Value = serde_json::from_str(&line).unwrap_or_default();
            if message["event"] == "open"
                && let Some(url) = message["url"].as_str().and_then(|url| url.parse().ok())
            {
                show(&app, url);
            }
            update::message(&app, &message);
        }
        let quitting = app.state::<Starter>().stdin.lock().unwrap().is_none();
        if !quitting {
            stopped(&app);
        }
    });
    Ok(())
}

fn show(app: &AppHandle, url: Url) {
    dock(app, true);
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.navigate(url);
        let _ = window.set_focus();
        return;
    }
    let origin = url.origin();
    let window = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(url))
        .title("Beamos")
        .inner_size(1100.0, 800.0)
        .on_navigation(move |to| {
            let ours = to.origin() == origin;
            // WebKit asks here first for a link to a new window as well, and after a no it never asks on_new_window.
            if !ours && to.scheme() == "https" {
                let _ = Command::new("/usr/bin/open").arg(to.as_str()).status();
            }
            ours
        })
        .on_page_load(|window, load| {
            let there = load.event() == PageLoadEvent::Finished && load.url().path() == "/";
            if there && window.state::<Starter>().to_updates.swap(false, Ordering::Relaxed) {
                let _ = window.eval(TO_UPDATES);
            }
        })
        .on_new_window(|_, _| NewWindowResponse::Deny);
    if window.build().is_err() {
        eprintln!("cannot open the window"); // without the error, which could hold the address
    }
}

fn stopped(app: &AppHandle) {
    dock(app, true);
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.destroy();
    }
    if let Some(window) = app.get_webview_window("stopped") {
        let _ = window.set_focus();
        return;
    }
    let window = WebviewWindowBuilder::new(app, "stopped", WebviewUrl::default())
        .title("Beamos")
        .inner_size(600.0, 400.0);
    if let Err(error) = window.build() {
        eprintln!("cannot open the window: {error}");
    }
}

// A new window needs a new sign-in address, so ask the starter for one; it arrives in show().
fn open(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.set_focus();
        return;
    }
    if !app.state::<Starter>().send("open") {
        stopped(app);
    }
}

fn open_updates(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.eval(TO_UPDATES);
    } else {
        app.state::<Starter>().to_updates.store(true, Ordering::Relaxed);
    }
    open(app);
}

// With the window closed, only the menu bar icon is left.
fn dock(app: &AppHandle, shown: bool) {
    let policy = if shown { ActivationPolicy::Regular } else { ActivationPolicy::Accessory };
    let _ = app.set_activation_policy(policy);
}

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(Starter::default())
        .manage(update::Updates::default())
        .setup(|app| {
            let menu = MenuBuilder::new(app)
                .item(&MenuItemBuilder::with_id("open", "Open Beamos").build(app)?)
                .item(&MenuItemBuilder::with_id("updates", "Check for Updates").build(app)?)
                .item(&MenuItemBuilder::with_id("quit", "Quit Beamos").build(app)?)
                .build()?;
            TrayIconBuilder::new()
                .icon(Image::from_bytes(include_bytes!("../icons/tray.png"))?)
                .tooltip("Beamos")
                .menu(&menu)
                .on_menu_event(|app, event| match event.id().as_ref() {
                    "quit" => app.exit(0),
                    "updates" => {
                        update::from_menu(app);
                        open_updates(app);
                    }
                    _ => open(app),
                })
                .build(app)?;
            if let Err(error) = start(app.handle()) {
                eprintln!("cannot start: {error}");
                stopped(app.handle());
            }
            update::start(app.handle())?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("the app's own files are broken");
    app.run(|app, event| match event {
        // The last window was closed. A cast goes on.
        RunEvent::ExitRequested { api, code: None, .. } => {
            api.prevent_exit();
            dock(app, false);
        }
        RunEvent::Reopen { has_visible_windows: false, .. } => open(app),
        RunEvent::Exit => {
            let starter = app.state::<Starter>();
            drop(starter.stdin.lock().unwrap().take()); // the starter then ends the relay and itself
            if let Some(mut child) = starter.child.lock().unwrap().take() {
                let _ = child.wait();
            }
        }
        _ => {}
    });
}
