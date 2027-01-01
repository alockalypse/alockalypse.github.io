//! A small window for the PC assistant: what it heard and did, a microphone
//! button, and a keyboard shortcut that can be switched on and off.
//!
//! It can't do anything to the PC itself. It only passes requests to
//! assistant.py, and opens settings.toml when asked.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod bridge;

use std::path::{Path, PathBuf};
use std::process::Command;
use std::str::FromStr;

use bridge::{Bridge, Event, State};
use eframe::egui::{self, Color32, RichText};
use global_hotkey::hotkey::HotKey;
use global_hotkey::{GlobalHotKeyEvent, GlobalHotKeyManager, HotKeyState};
use serde::{Deserialize, Serialize};

const MAX_LINES: usize = 200;
const PROBLEM: Color32 = Color32::from_rgb(230, 120, 80);
const LISTENING: Color32 = Color32::from_rgb(200, 50, 50);

/// Choices made in the window, kept for next time in app-state.json.
#[derive(Serialize, Deserialize)]
#[serde(default)]
struct Choices {
    shortcut_on: bool,
    /// Empty until it's changed here. Until then settings.toml decides.
    speak: Option<bool>,
}

impl Default for Choices {
    fn default() -> Self {
        Self {
            shortcut_on: true,
            speak: None,
        }
    }
}

impl Choices {
    fn load(path: &Path) -> Self {
        std::fs::read_to_string(path)
            .ok()
            .and_then(|text| serde_json::from_str(&text).ok())
            .unwrap_or_default()
    }

    fn save(&self, path: &Path) -> Result<(), String> {
        let text = serde_json::to_string_pretty(self).expect("plain values");
        std::fs::write(path, text).map_err(|error| format!("I couldn't save that choice: {error}"))
    }
}

enum Who {
    You,
    Assistant,
    Problem,
}

struct Line {
    who: Who,
    text: String,
    detail: String,
}

struct App {
    folder: PathBuf,
    choices: Choices,
    bridge: Option<Bridge>,
    state: State,
    speak: bool,
    test_mode: bool,
    lines: Vec<Line>,
    typed: String,
    shortcut_name: String,
    shortcut: Option<HotKey>, // set while it is registered with Windows
    hotkeys: Option<GlobalHotKeyManager>,
}

impl App {
    fn new(context: &egui::Context, folder: PathBuf) -> Self {
        let choices = Choices::load(&folder.join("app-state.json"));
        let mut app = Self {
            folder,
            choices,
            bridge: None,
            state: State::Stopped,
            speak: false,
            test_mode: false,
            lines: Vec::new(),
            typed: String::new(),
            shortcut_name: String::new(),
            shortcut: None,
            hotkeys: GlobalHotKeyManager::new().ok(),
        };
        app.start(context);
        app
    }

    fn start(&mut self, context: &egui::Context) {
        self.stop();
        let wake = context.clone();
        match Bridge::start(&self.folder, move || wake.request_repaint()) {
            Ok(bridge) => {
                // This runs as soon as the shortcut is pressed, even when the window is minimised.
                let sender = bridge.sender.clone();
                GlobalHotKeyEvent::set_event_handler(Some(move |event: GlobalHotKeyEvent| {
                    if event.state() == HotKeyState::Pressed {
                        sender.microphone();
                    }
                }));
                self.state = State::Loading;
                self.bridge = Some(bridge);
            }
            Err(problem) => self.add(Who::Problem, problem, String::new()),
        }
    }

    fn stop(&mut self) {
        self.release_shortcut();
        self.bridge = None;
        self.state = State::Stopped;
    }

    fn add(&mut self, who: Who, text: String, detail: String) {
        if self.lines.len() == MAX_LINES {
            self.lines.remove(0);
        }
        self.lines.push(Line { who, text, detail });
    }

    fn handle_events(&mut self) {
        while let Some(event) = self.bridge.as_ref().and_then(|b| b.events.try_recv().ok()) {
            match event {
                Event::Ready { shortcut, speak } => {
                    self.shortcut_name = shortcut;
                    self.speak = self.choices.speak.unwrap_or(speak);
                    if let Some(bridge) = &self.bridge {
                        bridge.sender.speak(self.speak);
                        bridge.sender.test_mode(self.test_mode);
                    }
                    if self.choices.shortcut_on {
                        self.register_shortcut();
                    }
                }
                Event::State { state } => self.state = state,
                Event::You { text } => self.add(Who::You, text, String::new()),
                Event::Reply { text, detail } => {
                    self.add(Who::Assistant, text.trim().into(), detail)
                }
                Event::Problem { text, detail } => self.add(Who::Problem, text, detail),
                Event::Ended { reason } => {
                    self.stop();
                    self.add(Who::Problem, "The assistant stopped.".into(), reason);
                }
            }
        }
    }

    // ---------- The keyboard shortcut ----------

    fn register_shortcut(&mut self) {
        self.release_shortcut();
        let name = self.shortcut_name.clone();
        let Ok(hotkey) = HotKey::from_str(&name) else {
            self.add(
                Who::Problem,
                format!("I don't understand the shortcut \"{name}\"."),
                "Change it under [app] in settings.toml, then press Restart.".into(),
            );
            return;
        };
        match self
            .hotkeys
            .as_ref()
            .map(|hotkeys| hotkeys.register(hotkey))
        {
            Some(Ok(())) => self.shortcut = Some(hotkey),
            _ => self.add(
                Who::Problem,
                format!("I couldn't turn on {name}. Another program may be using it."),
                "Choose a different one under [app] in settings.toml, then press Restart.".into(),
            ),
        }
    }

    fn release_shortcut(&mut self) {
        if let (Some(hotkeys), Some(hotkey)) = (&self.hotkeys, self.shortcut.take()) {
            let _ = hotkeys.unregister(hotkey);
        }
    }

    fn save_choices(&mut self) {
        if let Err(problem) = self.choices.save(&self.folder.join("app-state.json")) {
            self.add(Who::Problem, problem, String::new());
        }
    }

    fn open_settings(&mut self) {
        let editor = if cfg!(windows) {
            "notepad.exe"
        } else {
            "xdg-open"
        };
        if let Err(error) = Command::new(editor)
            .arg(self.folder.join("settings.toml"))
            .spawn()
        {
            self.add(
                Who::Problem,
                format!("I couldn't open settings.toml: {error}"),
                String::new(),
            );
        }
    }

    // ---------- The window ----------

    fn controls(&mut self, ui: &mut egui::Ui) {
        ui.add_space(6.0);
        ui.horizontal_wrapped(|ui| {
            let (colour, words) = match self.state {
                State::Loading => (Color32::GOLD, "Loading, this can take a minute or two..."),
                State::Idle => (Color32::from_rgb(90, 180, 100), "Ready"),
                State::Listening => (LISTENING, "Listening..."),
                State::Thinking => (Color32::GOLD, "Thinking..."),
                State::Stopped => (Color32::GRAY, "Not running"),
            };
            let (dot, _) = ui.allocate_exact_size(egui::vec2(12.0, 12.0), egui::Sense::hover());
            ui.painter().circle_filled(dot.center(), 5.0, colour);
            ui.label(RichText::new(words).strong());
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                let label = if self.bridge.is_some() {
                    "Restart"
                } else {
                    "Start"
                };
                if ui
                    .button(label)
                    .on_hover_text("Also picks up changes to the settings")
                    .clicked()
                {
                    let context = ui.ctx().clone();
                    self.start(&context);
                }
                if ui
                    .button("Settings")
                    .on_hover_text("Opens settings.toml")
                    .clicked()
                {
                    self.open_settings();
                }
            });
        });
        ui.horizontal_wrapped(|ui| {
            let label = if self.shortcut_name.is_empty() {
                "Shortcut".to_owned()
            } else {
                format!("Shortcut ({})", self.shortcut_name)
            };
            if ui.checkbox(&mut self.choices.shortcut_on, label).changed() {
                if !self.choices.shortcut_on {
                    self.release_shortcut();
                } else if !self.shortcut_name.is_empty() {
                    self.register_shortcut();
                }
                self.save_choices();
            }
            if ui.checkbox(&mut self.speak, "Speak replies").changed() {
                self.choices.speak = Some(self.speak);
                if let Some(bridge) = &self.bridge {
                    bridge.sender.speak(self.speak);
                }
                self.save_choices();
            }
            let test_mode = ui
                .checkbox(&mut self.test_mode, "Test mode")
                .on_hover_text("Says what it would do, without doing it");
            if test_mode.changed()
                && let Some(bridge) = &self.bridge
            {
                bridge.sender.test_mode(self.test_mode);
            }
        });
        ui.add_space(4.0);
    }

    fn input(&mut self, ui: &mut egui::Ui) {
        ui.add_space(6.0);
        let Some(sender) = self.bridge.as_ref().map(|bridge| bridge.sender.clone()) else {
            ui.label("Press Start to run the assistant.");
            ui.add_space(6.0);
            return;
        };
        ui.horizontal(|ui| {
            let listening = self.state == State::Listening;
            let button = if listening {
                egui::Button::new(RichText::new("Stop and send").color(Color32::WHITE))
                    .fill(LISTENING)
            } else {
                egui::Button::new("Listen")
            };
            if ui.add(button).clicked() {
                sender.microphone();
            }
            if listening && ui.button("Cancel").clicked() {
                sender.cancel();
            }
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                let send = ui.button("Send").clicked();
                let field = egui::TextEdit::singleline(&mut self.typed)
                    .hint_text("Type a request")
                    .desired_width(f32::INFINITY);
                let field = ui.add(field);
                let enter =
                    field.lost_focus() && ui.input(|input| input.key_pressed(egui::Key::Enter));
                if (send || enter) && !self.typed.trim().is_empty() {
                    sender.text(self.typed.trim());
                    self.typed.clear();
                    field.request_focus();
                }
            });
        });
        ui.add_space(6.0);
    }

    fn conversation(&self, ui: &mut egui::Ui) {
        egui::ScrollArea::vertical()
            .auto_shrink([false, false])
            .stick_to_bottom(true)
            .show(ui, |ui| {
                if self.lines.is_empty() {
                    ui.weak("Try \"open Spotify\", \"set a 10 minute timer\" or \"make a note to buy milk\".");
                }
                for line in &self.lines {
                    let text = match line.who {
                        Who::You => RichText::new(format!("You: {}", line.text)).strong(),
                        Who::Assistant => RichText::new(&line.text),
                        Who::Problem => RichText::new(&line.text).color(PROBLEM),
                    };
                    ui.label(text);
                    if !line.detail.is_empty() {
                        ui.label(RichText::new(&line.detail).small().weak());
                    }
                    ui.add_space(4.0);
                }
            });
    }
}

impl eframe::App for App {
    fn logic(&mut self, _context: &egui::Context, _frame: &mut eframe::Frame) {
        self.handle_events();
    }

    fn ui(&mut self, ui: &mut egui::Ui, _frame: &mut eframe::Frame) {
        egui::Panel::top("controls").show(ui, |ui| self.controls(ui));
        egui::Panel::bottom("input").show(ui, |ui| self.input(ui));
        egui::CentralPanel::default().show(ui, |ui| self.conversation(ui));
    }

    fn on_exit(&mut self, _gl: Option<&eframe::glow::Context>) {
        self.stop();
    }
}

fn main() -> eframe::Result {
    let here = std::env::current_exe().unwrap_or_default();
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([520.0, 440.0])
            .with_min_inner_size([420.0, 260.0]),
        ..Default::default()
    };
    eframe::run_native(
        "PC assistant",
        options,
        Box::new(move |creation| {
            let folder = bridge::find_folder(&here)
                .ok_or("Keep this program inside the pc-assistant folder, next to assistant.py.")?;
            Ok(Box::new(App::new(&creation.egui_ctx, folder)))
        }),
    )
}
