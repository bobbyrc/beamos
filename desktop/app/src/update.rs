// Updates. The page may only ask for a check, for an install and for the switch; this file decides everything else.
// An install starts only from a click in the app's own dialog, because a plugin's code in the page can send what the page can.
use crate::Starter;
#[cfg(target_os = "macos")]
use objc2_app_kit::{NSWindow, NSWindowOcclusionState};
use serde_json::{Value, json};
use std::{
    fs,
    path::PathBuf,
    sync::Mutex,
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tauri::{AppHandle, Manager, WebviewWindow, async_runtime::block_on};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogResult};
use tauri_plugin_updater::{Update, UpdaterExt};

const DAY: u64 = 24 * 60 * 60;
const LATER: Duration = Duration::from_secs(10 * 60);

#[derive(Default)]
pub struct Updates(Mutex<State>);

#[derive(Default)]
struct State {
    file: PathBuf,
    auto: bool,
    last_check: Option<u64>, // seconds since 1970
    found: Option<Update>,
    phase: &'static str, // what the page shows: see settings.js
    percent: u64,
    error: String,
    busy: bool, // a check, a dialog or an install is going on
    quiet_until: Option<Instant>,
    casting: Option<String>, // the TV's name
    on_device: bool, // something plays in the page
    waiting: bool, // for playback to stop
}

/// False in a build without a public key, which could not verify an update.
fn enabled(app: &AppHandle) -> bool {
    let key = app.config().plugins.0.get("updater").and_then(|updater| updater["pubkey"].as_str());
    key.is_some_and(|key| !key.is_empty())
}

pub fn start(app: &AppHandle) -> tauri::Result<()> {
    let file = app.path().app_local_data_dir()?.join("updates.json");
    let saved: Value = fs::read(&file).ok().and_then(|text| serde_json::from_slice(&text).ok()).unwrap_or_default();
    change(app, |state| {
        state.file = file;
        state.auto = saved["auto"] != false;
        state.last_check = saved["lastCheck"].as_u64();
        state.phase = if enabled(app) { "idle" } else { "off" };
    });
    if enabled(app) {
        let app = app.clone();
        thread::spawn(move || {
            thread::sleep(Duration::from_secs(60));
            let mut first = true;
            loop {
                // By the clock, because a sleeping Mac also stops this thread.
                let due = first || app.state::<Updates>().0.lock().unwrap().last_check.is_none_or(|last| now().saturating_sub(last) >= DAY);
                if due && app.state::<Updates>().0.lock().unwrap().auto {
                    check(&app, false);
                }
                first = false;
                thread::sleep(Duration::from_secs(10 * 60));
            }
        });
    }
    Ok(())
}

/// A message of the starter, which passes on what the page asked.
pub fn message(app: &AppHandle, message: &Value) {
    match message["event"].as_str() {
        Some("playing") => change(app, |state| {
            state.casting = message["tv"].as_str().map(str::to_owned);
            state.on_device = message["device"] == true;
        }),
        Some("update-cancel") => change(app, |state| state.waiting = false),
        Some("update-check") => in_background(app, |app| check(app, true)),
        Some("update-install") => in_background(app, ask),
        Some("update-auto") => {
            change(app, |state| state.auto = message["on"] == true);
            save(app);
        }
        _ => {}
    }
}

/// The menu bar entry. Unlike a request of the page, it is surely the user, so it also ends the quiet time after "Later".
pub fn from_menu(app: &AppHandle) {
    change(app, |state| state.quiet_until = None);
    in_background(app, |app| check(app, true));
}

fn in_background(app: &AppHandle, work: impl FnOnce(&AppHandle) + Send + 'static) {
    let app = app.clone();
    if enabled(&app) {
        thread::spawn(move || work(&app));
    }
}

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |time| time.as_secs())
}

fn save(app: &AppHandle) {
    let updates = app.state::<Updates>();
    let state = updates.0.lock().unwrap();
    let _ = fs::write(&state.file, json!({ "auto": state.auto, "lastCheck": state.last_check }).to_string());
}

/// Changes the state and sends it to the page.
fn change<T>(app: &AppHandle, with: impl FnOnce(&mut State) -> T) -> T {
    let updates = app.state::<Updates>();
    let mut state = updates.0.lock().unwrap();
    let result = with(&mut state);
    let found = state.found.as_ref();
    let view = json!({
        "installed": app.package_info().version.to_string(), "auto": state.auto, "lastCheck": state.last_check,
        "phase": state.phase, "percent": state.percent, "error": state.error,
        "version": found.map(|update| &update.version), "notes": found.and_then(|update| update.body.as_ref()),
    });
    app.state::<Starter>().send(&format!("update {view}"));
    result
}

/// Takes the one place for a check, a dialog or an install.
fn begin(app: &AppHandle, phase: &'static str) -> bool {
    change(app, |state| {
        if state.busy {
            return false;
        }
        (state.busy, state.phase, state.percent) = (true, phase, 0);
        state.error.clear();
        true
    })
}

fn end(app: &AppHandle, error: String) {
    change(app, |state| {
        state.busy = false;
        state.phase = if state.found.is_some() { "available" } else { "idle" };
        state.error = error;
    });
}

/// The plugin's text as a sentence.
fn reason(error: &tauri_plugin_updater::Error) -> String {
    format!("{}.", error.to_string().replace('`', "").trim_end_matches('.'))
}

fn check(app: &AppHandle, by_user: bool) {
    if !begin(app, "checking") {
        return;
    }
    let result = app.updater().and_then(|updater| block_on(updater.check()));
    let error = match result {
        Ok(found) => {
            change(app, |state| (state.found, state.last_check) = (found, Some(now())));
            save(app);
            String::new()
        }
        Err(error) if by_user => format!("The check failed. {}", reason(&error)),
        Err(_) => String::new(), // nobody asked, so nobody is told; the next check may work
    };
    end(app, error);
}

fn ask(app: &AppHandle) {
    let ready = change(app, |state| {
        let quiet = state.quiet_until.is_some_and(|until| until > Instant::now());
        if quiet && !state.busy {
            state.error = "You chose Later. Use Check for updates in the menu bar, or try again in 10 minutes.".into();
        }
        state.found.is_some() && !quiet
    });
    if !ready || !begin(app, "asking") {
        return;
    }
    // It waits for the person to come to the window, and so never comes up over a film in full screen.
    let window = loop {
        match visible_window(app) {
            Some(window) => break window,
            None => thread::sleep(Duration::from_secs(1)),
        }
    };
    let (update, casting, on_device) = change(app, |state| (state.found.clone().unwrap(), state.casting.clone(), state.on_device));
    let (install, at_end, later) = ("Download and Install", "When Playback Stops", "Later");
    let mut text = format!("You have version {}.", update.current_version);
    let notes: String = update.body.iter().flat_map(|notes| notes.chars()).take(400).collect();
    if !notes.trim().is_empty() {
        text += &format!("\n\n{}", notes.trim());
    }
    let ends: Vec<String> = casting.map(|tv| format!("the cast on {tv}")).into_iter().chain(on_device.then(|| "what plays on this device".into())).collect();
    let buttons = if ends.is_empty() {
        MessageDialogButtons::OkCancelCustom(install.into(), later.into())
    } else {
        text += &format!("\n\nInstalling ends {}.", ends.join(" and "));
        MessageDialogButtons::YesNoCancelCustom(install.into(), at_end.into(), later.into())
    };
    let dialog = app.dialog().message(text).title(format!("Beamos {} is available", update.version)).buttons(buttons).parent(&window);
    let answer = match dialog.blocking_show_with_result() {
        MessageDialogResult::Custom(label) => label,
        MessageDialogResult::Ok | MessageDialogResult::Yes => install.into(),
        MessageDialogResult::No => at_end.into(),
        MessageDialogResult::Cancel => later.into(),
    };
    if answer == at_end {
        change(app, |state| (state.phase, state.waiting) = ("waiting", true));
        loop {
            thread::sleep(Duration::from_secs(1));
            let (waiting, playing) = {
                let updates = app.state::<Updates>();
                let state = updates.0.lock().unwrap();
                (state.waiting, state.casting.is_some() || state.on_device)
            };
            if !waiting {
                return end(app, String::new());
            }
            if !playing {
                break;
            }
        }
    } else if answer != install {
        change(app, |state| state.quiet_until = Some(Instant::now() + LATER));
        return end(app, String::new());
    }
    change(app, |state| state.phase = "downloading");
    match download_and_install(app, &update) {
        Ok(()) => app.request_restart(), // ends the starter as quitting does
        Err(error) => end(app, format!("The update was not installed, and Beamos {} keeps working. {}", update.current_version, reason(&error))),
    }
}

fn download_and_install(app: &AppHandle, update: &Update) -> tauri_plugin_updater::Result<()> {
    let mut done = 0;
    // Refuses an archive whose signature is wrong or, by requireSignedVersion, names another version than the list did.
    let archive = block_on(update.download(
        |size, total| {
            done += size as u64;
            let percent = total.map_or(0, |total| (done * 100 / total.max(1)).min(100));
            if percent != app.state::<Updates>().0.lock().unwrap().percent {
                change(app, |state| state.percent = percent);
            }
        },
        || {},
    ))?;
    change(app, |state| state.phase = "installing");
    update.install(archive)
}

/// The app's window, if the person is in it. Windows does not tell whether another window covers it.
#[cfg(windows)]
fn visible_window(app: &AppHandle) -> Option<WebviewWindow> {
    app.get_webview_window("main").filter(|window| window.is_focused().unwrap_or(false))
}

/// The app's window, if at least a part of it can be seen: not closed, minimised, covered, or behind an app in full screen.
#[cfg(target_os = "macos")]
fn visible_window(app: &AppHandle) -> Option<WebviewWindow> {
    let window = app.get_webview_window("main")?;
    let (answer, result) = std::sync::mpsc::channel();
    let asked = window.clone();
    app.run_on_main_thread(move || {
        // Safety: the main thread owns the window, and `asked` keeps it alive.
        let native = asked.ns_window().map(|native| unsafe { &*native.cast::<NSWindow>() });
        let _ = answer.send(native.is_ok_and(|native| native.occlusionState().contains(NSWindowOcclusionState::Visible)));
    })
    .ok()?;
    result.recv().unwrap_or(false).then_some(window)
}
