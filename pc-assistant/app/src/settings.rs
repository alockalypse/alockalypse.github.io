//! The settings window. It edits a copy, and assistant.py checks and saves that copy
//! when Save is pressed. The switches aren't part of it: they work straight away.

use std::path::{Path, PathBuf};
use std::str::FromStr;
use std::sync::{Arc, Mutex};

use eframe::egui::{
    self, Align, Color32, ComboBox, Frame, Key, Layout, Margin, Modifiers, Panel, RichText, ScrollArea,
    Sense, Stroke, TextEdit, Ui, ViewportBuilder, ViewportCommand, ViewportId, vec2,
};
use global_hotkey::hotkey::HotKey;
use serde::{Deserialize, Serialize};

use crate::bridge::Sender;
use crate::{BRIGHT, FAINT, PROBLEM};

const TITLE: &str = "Vesper settings";
const BACK: Color32 = Color32::from_rgb(17, 22, 31);
const SIDE: Color32 = Color32::from_rgb(23, 29, 40);
const CARD: Color32 = Color32::from_rgb(28, 35, 47);
const ACCENT: Color32 = Color32::from_rgb(84, 208, 240);
const MAX_MISSED: usize = 200;

/// Kokoro's clearer English voices.
const VOICES: [(&str, &str); 9] = [
    ("af_heart", "Heart (American, female)"),
    ("af_bella", "Bella (American, female)"),
    ("am_michael", "Michael (American, male)"),
    ("am_fenrir", "Fenrir (American, male)"),
    ("am_puck", "Puck (American, male)"),
    ("bf_emma", "Emma (British, female)"),
    ("bf_isabella", "Isabella (British, female)"),
    ("bm_george", "George (British, male)"),
    ("bm_fable", "Fable (British, male)"),
];

// ---------- What is saved ----------

#[derive(Clone, Debug, Default, Deserialize, PartialEq, Serialize)]
pub struct AppRow {
    /// What you call it.
    pub say: String,
    /// Its name in the Start menu.
    pub name: String,
    /// The program behind its windows, or empty.
    pub program: String,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq, Serialize)]
pub struct Mode {
    pub name: String,
    pub open: Vec<String>,
    pub close: Vec<String>,
    pub minimise: Vec<String>,
}

/// The settings as assistant.py sends and takes them. See user_settings.py.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Serialize)]
pub struct Settings {
    pub apps: Vec<AppRow>,
    pub modes: Vec<Mode>,
    pub shortcut: String,
    pub wake_word: String,
    pub voice: String,
    pub speed: f64,
    pub search_folders: Vec<String>,
    pub notes_file: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct Installed {
    pub name: String,
    pub program: String,
}

/// The switches, which work straight away.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Switches {
    pub wake: bool,
    pub shortcut: bool,
    pub island: bool,
    pub speak: bool,
    pub test_mode: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
enum Does {
    #[default]
    Nothing,
    Open,
    Close,
    Minimise,
}

impl Does {
    const ALL: [Self; 4] = [Self::Nothing, Self::Open, Self::Close, Self::Minimise];

    fn name(self) -> &'static str {
        match self {
            Self::Nothing => "Leave alone",
            Self::Open => "Open",
            Self::Close => "Close",
            Self::Minimise => "Minimise",
        }
    }
}

/// The copy being edited. A mode keeps one choice for each app, in the same order as
/// the apps, so that renaming an app can't break a mode.
#[derive(Default)]
struct Draft {
    plain: Settings, // its modes are left empty
    modes: Vec<(String, Vec<Does>)>,
}

impl Draft {
    fn new(settings: &Settings) -> Self {
        let has = |list: &[String], app: &AppRow| {
            let say = app.say.trim().to_lowercase();
            list.iter().any(|name| name.trim().to_lowercase() == say)
        };
        let modes = settings.modes.iter().map(|mode| {
            let does = settings.apps.iter().map(|app| match () {
                () if has(&mode.open, app) => Does::Open,
                () if has(&mode.close, app) => Does::Close,
                () if has(&mode.minimise, app) => Does::Minimise,
                () => Does::Nothing,
            });
            (mode.name.clone(), does.collect())
        });
        Self {
            modes: modes.collect(),
            plain: Settings {
                modes: Vec::new(),
                ..settings.clone()
            },
        }
    }

    fn settings(&self) -> Settings {
        let modes = self.modes.iter().map(|(name, does)| {
            let apps = |wanted: Does| {
                let chosen = self.plain.apps.iter().zip(does);
                let chosen = chosen.filter(|(_, does)| **does == wanted);
                chosen.map(|(app, _)| app.say.clone()).collect()
            };
            Mode {
                name: name.clone(),
                open: apps(Does::Open),
                close: apps(Does::Close),
                minimise: apps(Does::Minimise),
            }
        });
        Settings {
            modes: modes.collect(),
            ..self.plain.clone()
        }
    }

    fn add_app(&mut self, app: &Installed) {
        // First in the list, where it can be seen.
        let row = AppRow {
            say: app.name.to_lowercase(),
            name: app.name.clone(),
            program: app.program.clone(),
        };
        self.plain.apps.insert(0, row);
        for (_, does) in &mut self.modes {
            does.insert(0, Does::Nothing);
        }
    }

    fn remove_app(&mut self, index: usize) {
        self.plain.apps.remove(index);
        for (_, does) in &mut self.modes {
            does.remove(index);
        }
    }
}

// ---------- The window ----------

#[derive(Clone, Copy, Debug, Default, PartialEq)]
enum Page {
    #[default]
    General,
    Apps,
    Modes,
    Voice,
    Files,
    Missed,
}

impl Page {
    const ALL: [(Self, &str); 6] = [
        (Self::General, "General"),
        (Self::Apps, "Apps"),
        (Self::Modes, "Modes"),
        (Self::Voice, "Voice"),
        (Self::Files, "Files"),
        (Self::Missed, "Missed requests"),
    ];
}

#[derive(Clone, Copy)]
enum Pick {
    Folder,
    Notes,
}

#[derive(Default)]
struct Inside {
    sender: Option<Sender>,
    saved: Settings,
    draft: Draft,
    switches: Switches,
    switched: bool,
    page: Page,
    installed: Option<Vec<Installed>>,
    open_programs: Vec<String>,
    search: String,
    /// The app whose program is being looked at, by its place in the list.
    more: Option<usize>,
    new_mode: String,
    /// What happened when it was last saved, and whether that is a problem.
    note: Option<(String, bool)>,
    /// Waiting for the new shortcut to be pressed.
    capturing: bool,
    missed: Vec<[String; 3]>,
    picked: Arc<Mutex<Option<(Pick, PathBuf)>>>,
    close: bool,
}

#[derive(Default)]
pub struct Window {
    open: bool,
    icon: Arc<egui::IconData>,
    inside: Arc<Mutex<Inside>>,
}

impl Window {
    fn id() -> ViewportId {
        ViewportId::from_hash_of(TITLE)
    }

    pub fn open(&mut self, context: &egui::Context, missed_file: &Path) {
        if self.open {
            context.send_viewport_cmd_to(Self::id(), ViewportCommand::Minimized(false));
            context.send_viewport_cmd_to(Self::id(), ViewportCommand::Focus);
        }
        self.open = true;
        self.icon = Arc::new(crate::tray::icon());
        // The main window may be hidden, and this one only opens when that is drawn.
        context.send_viewport_cmd(ViewportCommand::RequestPaintWhileHidden);
        let mut inside = self.inside.lock().unwrap();
        inside.missed = missed(&std::fs::read(missed_file).unwrap_or_default());
        if let Some(sender) = &inside.sender {
            sender.list_apps();
        }
    }

    /// The assistant started, with these settings in use, or stopped.
    pub fn running(&self, sender: Option<Sender>) {
        self.inside.lock().unwrap().sender = sender;
    }

    /// These settings are in use now. Edits that aren't saved yet are kept, unless
    /// `saved` says that they are what was just saved.
    pub fn in_use(&self, settings: Settings, saved: bool) {
        let mut inside = self.inside.lock().unwrap();
        if saved || !inside.edited() {
            inside.draft = Draft::new(&settings);
        }
        if saved {
            inside.note = Some(("Saved. It's in use now.".into(), false));
        }
        inside.saved = settings;
    }

    pub fn problem(&self, text: String) {
        self.inside.lock().unwrap().note = Some((text, true));
    }

    pub fn apps(&self, installed: Option<Vec<Installed>>, open_programs: Option<Vec<String>>) {
        let mut inside = self.inside.lock().unwrap();
        if installed.is_some() {
            inside.installed = installed;
        }
        if let Some(programs) = open_programs {
            inside.open_programs = programs;
        }
    }

    /// Keep the switches here and in the bar the same. Returns any change made here, and
    /// whether the shortcut should be let go of, so that a new one can be pressed.
    pub fn sync(&mut self, context: &egui::Context, now: Switches) -> (Option<Switches>, bool) {
        let mut inside = self.inside.lock().unwrap();
        if std::mem::take(&mut inside.close) {
            self.open = false;
            inside.capturing = false;
            context.send_viewport_cmd(ViewportCommand::RequestPaintWhileHidden);
        }
        if std::mem::take(&mut inside.switched) {
            return (Some(inside.switches), inside.capturing);
        }
        inside.switches = now;
        (None, inside.capturing)
    }

    /// Call whenever the main window is drawn.
    pub fn show(&self, context: &egui::Context) {
        if !self.open {
            return;
        }
        let icon = self.icon.clone();
        let window = ViewportBuilder::default()
            .with_title(TITLE)
            .with_icon(icon)
            .with_inner_size([760.0, 560.0])
            .with_min_inner_size([640.0, 420.0])
            .with_maximize_button(false);
        let inside = self.inside.clone();
        context.show_viewport_deferred(Self::id(), window, move |ui, _| {
            let mut inside = inside.lock().unwrap();
            let before = (inside.switches, inside.capturing);
            inside.show(ui);
            inside.switched |= before.0 != inside.switches;
            if ui.input(|input| input.viewport().close_requested()) {
                inside.close = true;
            }
            if inside.close || before != (inside.switches, inside.capturing) {
                ui.ctx().request_repaint_of(ViewportId::ROOT);
            }
        });
        context.request_repaint_of(Self::id());
    }
}

impl Inside {
    fn edited(&self) -> bool {
        // Made the same way, so that the order of a mode's apps makes no difference.
        self.draft.settings() != Draft::new(&self.saved).settings()
    }

    fn show(&mut self, ui: &mut Ui) {
        if let Some((pick, path)) = self.picked.lock().unwrap().take() {
            let path = path.to_string_lossy().into_owned();
            match pick {
                Pick::Folder if self.draft.plain.search_folders.contains(&path) => {}
                Pick::Folder => self.draft.plain.search_folders.push(path),
                Pick::Notes => self.draft.plain.notes_file = path,
            }
        }
        if self.capturing {
            self.capture(ui);
        }
        let frame = |colour, margin| Frame::new().fill(colour).inner_margin(margin);
        Panel::left("pages")
            .exact_size(170.0)
            .resizable(false)
            .show_separator_line(false)
            .frame(frame(SIDE, Margin::symmetric(12, 18)))
            .show(ui, |ui| self.pages(ui));
        Panel::bottom("save")
            .exact_size(58.0)
            .resizable(false)
            .show_separator_line(false)
            .frame(frame(BACK, Margin::symmetric(22, 12)))
            .show(ui, |ui| self.save_bar(ui));
        egui::CentralPanel::default()
            .frame(frame(BACK, Margin::symmetric(22, 18)))
            .show(ui, |ui| {
                let (_, title) = Page::ALL[self.page as usize];
                ui.label(RichText::new(title).size(22.0));
                ui.add_space(6.0);
                ScrollArea::vertical()
                    .id_salt(title)
                    .auto_shrink(false)
                    .show(ui, |ui| {
                        ui.set_max_width(ui.available_width() - 12.0); // room for the scroll bar
                        match self.page {
                            Page::General => self.general(ui),
                            Page::Apps => self.apps(ui),
                            Page::Modes => self.modes(ui),
                            Page::Voice => self.voice(ui),
                            Page::Files => self.files(ui),
                            Page::Missed => self.missed(ui),
                        }
                    });
            });
    }

    fn pages(&mut self, ui: &mut Ui) {
        for (page, name) in Page::ALL {
            let on = self.page == page;
            let text = RichText::new(name)
                .size(15.0)
                .color(if on { BRIGHT } else { FAINT });
            let fill = Color32::from_white_alpha(if on { 24 } else { 0 });
            let button = egui::Button::new(text)
                .fill(fill)
                .stroke(Stroke::NONE)
                .selected(on)
                .min_size(vec2(146.0, 32.0))
                .right_text("");
            if ui.add(button).clicked() {
                self.page = page;
                self.capturing = false;
            }
        }
    }

    fn save_bar(&mut self, ui: &mut Ui) {
        let edited = self.edited();
        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
            let save = egui::Button::new(RichText::new("Save").size(15.0).color(BACK))
                .fill(ACCENT)
                .min_size(vec2(90.0, 32.0));
            if ui.add_enabled(edited && self.sender.is_some(), save).clicked()
                && let Some(sender) = &self.sender
            {
                self.note = None;
                sender.save(&self.draft.settings());
            }
            if edited && ui.button("Undo changes").clicked() {
                self.draft = Draft::new(&self.saved);
                self.note = None;
            }
            ui.with_layout(Layout::left_to_right(Align::Center), |ui| {
                let (text, colour) = match &self.note {
                    _ if self.sender.is_none() => {
                        ("Vesper isn't running. Click the ring to start it.", PROBLEM)
                    }
                    Some((text, true)) => (text.as_str(), PROBLEM),
                    _ if edited => ("You have changes to save.", FAINT),
                    Some((text, false)) => (text.as_str(), FAINT),
                    None => ("", FAINT),
                };
                ui.add(egui::Label::new(RichText::new(text).color(colour)).wrap());
            });
        });
    }

    // ---------- The pages ----------

    fn general(&mut self, ui: &mut Ui) {
        let word = self.draft.plain.wake_word.clone();
        card(ui, |ui| {
            let help = "Keeps the microphone open. Anything else it hears is thrown away.";
            row(ui, &format!("Listen for \"{word}\""), help, |ui| {
                switch(ui, "Listen for the trigger word", &mut self.switches.wake)
            });
            row(ui, "Trigger word", "One word. An unusual one works best.", |ui| {
                text_box(ui, "Trigger word", &mut self.draft.plain.wake_word, 150.0)
            });
        });
        card(ui, |ui| {
            row(
                ui,
                "Keyboard shortcut",
                "Starts and stops listening from any program.",
                |ui| switch(ui, "Keyboard shortcut", &mut self.switches.shortcut),
            );
            let help = if self.capturing {
                "Hold Ctrl, Alt or Shift and press a key. Esc cancels."
            } else {
                "Click it, then press the keys you want."
            };
            row(ui, "Keys", help, |ui| {
                let text = if self.capturing {
                    "Press the keys...".to_owned()
                } else {
                    pretty(&self.draft.plain.shortcut)
                };
                if ui
                    .add(egui::Button::new(text).min_size(vec2(150.0, 30.0)))
                    .clicked()
                {
                    self.capturing = !self.capturing;
                }
            });
        });
        card(ui, |ui| {
            row(
                ui,
                "Floating island",
                "Shows what it hears and does, at the top of the screen.",
                |ui| switch(ui, "Floating island", &mut self.switches.island),
            );
            row(
                ui,
                "Test mode",
                "Only says what it would do. Turns off when you close Vesper.",
                |ui| switch(ui, "Test mode", &mut self.switches.test_mode),
            );
        });
    }

    fn apps(&mut self, ui: &mut Ui) {
        hint(
            ui,
            "The only apps it can open, switch to, minimise or close. Change the name to what you'd say.",
        );
        self.add_app(ui);
        let mut remove = None;
        for (index, app) in self.draft.plain.apps.iter_mut().enumerate() {
            card(ui, |ui| {
                row(ui, &app.name, "", |ui| {
                    if ui.button("Remove").clicked() {
                        remove = Some(index);
                    }
                    if ui.selectable_label(self.more == Some(index), "More").clicked() {
                        self.more = if self.more == Some(index) {
                            None
                        } else {
                            Some(index)
                        };
                        if let Some(sender) = &self.sender {
                            sender.list_apps(); // it may have been opened since
                        }
                    }
                    text_box(ui, &format!("What you call {}", app.name), &mut app.say, 150.0);
                    ui.label(RichText::new("Say").color(FAINT));
                });
                if app.program.is_empty() || self.more == Some(index) {
                    let help = "Used to minimise, close and switch to it. If that goes wrong, open the app and choose its program here.";
                    row(ui, "", help, |ui| {
                        ComboBox::from_id_salt(("program", index))
                            .selected_text(if app.program.is_empty() {
                                "Choose..."
                            } else {
                                app.program.as_str()
                            })
                            .width(190.0)
                            .show_ui(ui, |ui| {
                                for program in &self.open_programs {
                                    ui.selectable_value(&mut app.program, program.clone(), program);
                                }
                            });
                    });
                }
            });
        }
        if let Some(index) = remove {
            self.draft.remove_app(index);
            self.more = None;
        }
    }

    fn add_app(&mut self, ui: &mut Ui) {
        let Some(installed) = &self.installed else {
            hint(ui, "Reading your Start menu...");
            return;
        };
        let search = TextEdit::singleline(&mut self.search)
            .hint_text("Add an app: search your Start menu")
            .margin(Margin::symmetric(10, 7))
            .desired_width(f32::INFINITY);
        ui.add(search);
        let wanted = self.search.trim().to_lowercase();
        ui.add_space(4.0);
        if wanted.is_empty() {
            return;
        }
        let found: Vec<_> = installed
            .iter()
            .filter(|app| app.name.to_lowercase().contains(&wanted))
            .filter(|app| !self.draft.plain.apps.iter().any(|mine| mine.name == app.name))
            .take(8)
            .collect();
        if found.is_empty() {
            hint(ui, "Nothing else in your Start menu matches that.");
        }
        let mut add = None;
        for app in found {
            row(ui, &app.name, "", |ui| {
                if ui.button("Add").clicked() {
                    add = Some(app.clone());
                }
            });
        }
        if let Some(app) = add {
            self.draft.add_app(&app);
            self.more = None;
            self.search.clear();
        }
    }

    fn modes(&mut self, ui: &mut Ui) {
        hint(
            ui,
            "Say a mode's name, such as \"gaming mode\", to do all of its steps at once.",
        );
        let mut remove = None;
        for (index, (name, does)) in self.draft.modes.iter_mut().enumerate() {
            card(ui, |ui| {
                ui.horizontal(|ui| {
                    text_box(ui, "Name of the mode", name, 150.0);
                    ui.label(RichText::new("mode").color(FAINT));
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        if ui.button("Remove").clicked() {
                            remove = Some(index);
                        }
                    });
                });
                for (place, (app, does)) in self.draft.plain.apps.iter().zip(does).enumerate() {
                    row(ui, &app.name, "", |ui| {
                        let colour = if *does == Does::Nothing { FAINT } else { ACCENT };
                        ComboBox::from_id_salt(("does", index, place))
                            .selected_text(RichText::new(does.name()).color(colour))
                            .width(130.0)
                            .show_ui(ui, |ui| {
                                for choice in Does::ALL {
                                    ui.selectable_value(does, choice, choice.name());
                                }
                            });
                    });
                }
            });
        }
        if let Some(index) = remove {
            self.draft.modes.remove(index);
        }
        ui.add_space(8.0);
        ui.label(RichText::new("Add a mode").size(17.0));
        ui.horizontal(|ui| {
            let field = text_box(ui, "Name of the new mode", &mut self.new_mode, 200.0);
            let enter = field.lost_focus() && ui.input(|input| input.key_pressed(Key::Enter));
            let name = self.new_mode.trim();
            if (ui
                .add_enabled(!name.is_empty(), egui::Button::new("Add"))
                .clicked()
                || enter)
                && !name.is_empty()
            {
                let does = vec![Does::Nothing; self.draft.plain.apps.len()];
                self.draft.modes.push((name.to_lowercase(), does));
                self.new_mode.clear();
            }
        });
    }

    fn voice(&mut self, ui: &mut Ui) {
        card(ui, |ui| {
            row(ui, "Speak replies", "Reads its answers aloud.", |ui| {
                switch(ui, "Speak replies", &mut self.switches.speak)
            });
        });
        card(ui, |ui| {
            row(ui, "Voice", "", |ui| {
                let now = &mut self.draft.plain.voice;
                let name = VOICES.iter().find(|(id, _)| id == now);
                ComboBox::from_id_salt("voice")
                    .selected_text(name.map_or(now.clone(), |(_, name)| (*name).into()))
                    .width(230.0)
                    .show_ui(ui, |ui| {
                        for (id, name) in VOICES {
                            ui.selectable_value(now, id.to_owned(), name);
                        }
                    });
            });
            row(ui, "Speed", "", |ui| {
                let slider = egui::Slider::new(&mut self.draft.plain.speed, 0.5..=2.0)
                    .step_by(0.1)
                    .fixed_decimals(1)
                    .suffix("x");
                ui.add(slider);
            });
            let edited = self.edited();
            let help = if edited {
                "Save first, then you can hear it."
            } else {
                ""
            };
            row(ui, "Hear it", help, |ui| {
                if ui.add_enabled(!edited, egui::Button::new("Play")).clicked()
                    && let Some(sender) = &self.sender
                {
                    sender.try_voice();
                }
            });
        });
    }

    fn files(&mut self, ui: &mut Ui) {
        hint(
            ui,
            "\"Find my tax return\" looks at file names in these folders. It never opens the files.",
        );
        card(ui, |ui| {
            let mut remove = None;
            for (index, folder) in self.draft.plain.search_folders.iter().enumerate() {
                row(ui, folder, "", |ui| {
                    if ui.button("Remove").clicked() {
                        remove = Some(index);
                    }
                });
            }
            if let Some(index) = remove {
                self.draft.plain.search_folders.remove(index);
            }
            if ui.button("Add a folder...").clicked() {
                pick(ui.ctx(), Pick::Folder, self.picked.clone());
            }
        });
        card(ui, |ui| {
            row(ui, "Notes are added to", &self.draft.plain.notes_file, |ui| {
                if ui.button("Change...").clicked() {
                    pick(ui.ctx(), Pick::Notes, self.picked.clone());
                }
            });
        });
    }

    fn missed(&mut self, ui: &mut Ui) {
        if self.missed.is_empty() {
            hint(
                ui,
                "Nothing yet. Requests that it can't do are listed here, as ideas for what to add next.",
            );
            return;
        }
        ui.horizontal(|ui| {
            hint(ui, "Things you asked for that it couldn't do, newest first.");
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                if ui.button("Copy list").clicked() {
                    let lines: Vec<_> = self.missed.iter().map(|line| line.join(" | ")).collect();
                    ui.ctx().copy_text(lines.join("\n"));
                }
            });
        });
        for [time, request, reason] in &self.missed {
            card(ui, |ui| {
                row(ui, request, reason, |ui| {
                    ui.label(RichText::new(time).color(FAINT))
                })
            });
        }
    }

    /// Wait for a key to be pressed, to use as the new shortcut.
    fn capture(&mut self, ui: &Ui) {
        let pressed = ui.input(|input| {
            input.events.iter().find_map(|event| match event {
                egui::Event::Key {
                    key,
                    pressed: true,
                    modifiers,
                    ..
                } => Some((*key, *modifiers)),
                _ => None,
            })
        });
        match pressed {
            Some((Key::Escape, _)) => self.capturing = false,
            Some((key, modifiers)) => {
                if let Some(shortcut) = shortcut(key, modifiers) {
                    self.draft.plain.shortcut = shortcut;
                    self.capturing = false;
                }
            }
            None => {}
        }
    }
}

/// A shortcut as settings.toml writes it. None if it would get in the way of typing.
fn shortcut(key: Key, modifiers: Modifiers) -> Option<String> {
    let name = key.name().to_lowercase();
    let function_key = name.len() > 1 && name.starts_with('f') && name[1..].parse::<u8>().is_ok();
    let plain = name.len() == 1 && name.chars().all(|c| c.is_ascii_alphanumeric());
    if !(function_key || plain || key == Key::Space) || !(function_key || modifiers.ctrl || modifiers.alt) {
        return None;
    }
    let held = [
        (modifiers.ctrl, "ctrl+"),
        (modifiers.alt, "alt+"),
        (modifiers.shift, "shift+"),
    ];
    let held: String = held.iter().filter(|(on, _)| *on).map(|(_, name)| *name).collect();
    let shortcut = held + &name;
    HotKey::from_str(&shortcut).ok().map(|_| shortcut)
}

/// "ctrl+shift+f9" as "Ctrl + Shift + F9".
pub fn pretty(shortcut: &str) -> String {
    let part = |part: &str| {
        let part = part.trim();
        let first = part.chars().next().map(|c| c.to_uppercase().to_string());
        first.unwrap_or_default() + part.get(1..).unwrap_or_default()
    };
    shortcut.split('+').map(part).collect::<Vec<_>>().join(" + ")
}

/// The list that assistant.py keeps, newest first. Each line is: time | request | reason
fn missed(file: &[u8]) -> Vec<[String; 3]> {
    let text = String::from_utf8_lossy(file);
    let line = |line: &str| {
        let (time, rest) = line.split_once(" | ")?;
        let (request, reason) = rest.rsplit_once(" | ")?;
        Some([time.into(), request.into(), reason.into()])
    };
    text.lines().rev().filter_map(line).take(MAX_MISSED).collect()
}

/// Ask for a folder or file with Windows' own window, without holding up this one.
#[cfg(windows)]
fn pick(context: &egui::Context, pick: Pick, picked: Arc<Mutex<Option<(Pick, PathBuf)>>>) {
    let context = context.clone();
    std::thread::spawn(move || {
        let dialog = rfd::FileDialog::new();
        let path = match pick {
            Pick::Folder => dialog.set_title("Choose a folder to search").pick_folder(),
            Pick::Notes => dialog
                .set_title("Choose where notes are added")
                .set_file_name("assistant-notes.txt")
                .add_filter("Text", &["txt", "md"])
                .save_file(),
        };
        if let Some(path) = path {
            *picked.lock().unwrap() = Some((pick, path));
            context.request_repaint_of(Window::id());
        }
    });
}

#[cfg(not(windows))]
fn pick(_context: &egui::Context, _pick: Pick, _picked: Arc<Mutex<Option<(Pick, PathBuf)>>>) {}

// ---------- Pieces of the window ----------

fn card(ui: &mut Ui, contents: impl FnOnce(&mut Ui)) {
    Frame::new()
        .fill(CARD)
        .corner_radius(10)
        .inner_margin(Margin::symmetric(14, 10))
        .show(ui, |ui| {
            ui.set_width(ui.available_width());
            contents(ui);
        });
    ui.add_space(4.0);
}

/// A name and a line of help on the left, and something to change it on the right.
fn row<R>(ui: &mut Ui, name: &str, help: &str, control: impl FnOnce(&mut Ui) -> R) {
    ui.allocate_ui_with_layout(
        vec2(ui.available_width(), 34.0),
        Layout::right_to_left(Align::Center),
        |ui| {
            control(ui);
            ui.with_layout(Layout::top_down(Align::Min), |ui| {
                ui.spacing_mut().item_spacing.y = 1.0;
                if help.is_empty() {
                    ui.add_space(8.0);
                }
                if !name.is_empty() {
                    ui.add(egui::Label::new(RichText::new(name).size(15.0)).truncate());
                }
                if !help.is_empty() {
                    ui.add(egui::Label::new(RichText::new(help).color(FAINT)).wrap());
                }
            });
        },
    );
}

fn hint(ui: &mut Ui, text: &str) {
    ui.label(RichText::new(text).color(FAINT));
}

fn text_box(ui: &mut Ui, name: &str, text: &mut String, width: f32) -> egui::Response {
    let field = TextEdit::singleline(text)
        .margin(Margin::symmetric(8, 6))
        .desired_width(width);
    let response = ui.add(field);
    response.widget_info(|| egui::WidgetInfo::labeled(egui::Role::TextInput, true, name));
    response
}

fn switch(ui: &mut Ui, name: &str, on: &mut bool) {
    let (area, mut response) = ui.allocate_exact_size(vec2(40.0, 22.0), Sense::click());
    if response.clicked() {
        *on = !*on;
        response.mark_changed();
    }
    response.widget_info(|| egui::WidgetInfo::selected(egui::Role::CheckBox, true, *on, name));
    let along = ui.ctx().animate_bool_responsive(response.id, *on);
    let off = Color32::from_white_alpha(if response.hovered() { 60 } else { 44 });
    let fill = off.lerp_to_gamma(ACCENT, along);
    let painter = ui.painter();
    painter.rect_filled(area, 11.0, fill);
    if response.has_focus() {
        painter.rect_stroke(
            area.expand(2.0),
            13.0,
            Stroke::new(1.5, BRIGHT),
            egui::StrokeKind::Outside,
        );
    }
    let x = egui::lerp(area.left() + 11.0..=area.right() - 11.0, along);
    painter.circle_filled(egui::pos2(x, area.center().y), 8.0, Color32::WHITE);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn app(say: &str) -> AppRow {
        AppRow {
            say: say.into(),
            name: say.into(),
            program: String::new(),
        }
    }

    #[test]
    fn modes_follow_their_apps() {
        let settings = Settings {
            apps: vec![app("steam"), app("VS Code"), app("discord")],
            modes: vec![Mode {
                name: "work".into(),
                open: vec!["VS Code".into()],
                close: vec!["steam".into(), "discord".into()],
                minimise: vec![],
            }],
            ..Default::default()
        };
        let mut draft = Draft::new(&settings);
        assert_eq!(draft.settings(), settings);
        draft.plain.apps[1].say = "code".into();
        draft.remove_app(0);
        draft.add_app(&Installed {
            name: "Notepad".into(),
            program: "notepad.exe".into(),
        });
        let changed = draft.settings();
        assert_eq!(changed.modes[0].open, ["code"]);
        assert_eq!(changed.modes[0].close, ["discord"]);
        assert_eq!(changed.apps[0].say, "notepad");
    }

    #[test]
    fn makes_shortcuts_that_can_be_used() {
        let both = Modifiers::CTRL | Modifiers::SHIFT;
        assert_eq!(shortcut(Key::F9, both).unwrap(), "ctrl+shift+f9");
        assert_eq!(shortcut(Key::J, Modifiers::ALT).unwrap(), "alt+j");
        assert_eq!(shortcut(Key::Num1, Modifiers::CTRL).unwrap(), "ctrl+1");
        assert_eq!(shortcut(Key::Space, both).unwrap(), "ctrl+shift+space");
        assert_eq!(shortcut(Key::F2, Modifiers::NONE).unwrap(), "f2");
        for (key, held) in [
            (Key::A, Modifiers::NONE),
            (Key::A, Modifiers::SHIFT),
            (Key::F, Modifiers::NONE),
            (Key::Enter, both),
        ] {
            assert_eq!(shortcut(key, held), None, "{key:?}");
        }
        assert_eq!(pretty("ctrl+shift+f9"), "Ctrl + Shift + F9");
    }

    #[test]
    fn reads_the_missed_requests() {
        let file = "2027-01-01 10:00 | first | why\njunk\n2027-01-01 11:00 | a | b | why\n";
        let lines = missed(file.as_bytes());
        assert_eq!(lines[0], ["2027-01-01 11:00", "a | b", "why"]);
        assert_eq!(lines.len(), 2);
    }
}
