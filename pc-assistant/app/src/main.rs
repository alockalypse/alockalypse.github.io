//! Vesper, a slim glass bar for the PC assistant: a box to type in, what it did, a
//! keyboard shortcut, a trigger word and a floating island. The last three can each be
//! switched on and off.
//!
//! It can't do anything to the PC itself. It only passes requests to
//! assistant.py, along with any changes made in the settings window.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod bridge;
mod glass;
mod island;
mod settings;
mod tray;

use std::path::{Path, PathBuf};
use std::str::FromStr;
use std::time::{Duration, Instant};

use bridge::{Bridge, Event, State};
use eframe::egui::{self, Color32, RichText};
use global_hotkey::hotkey::HotKey;
use global_hotkey::{GlobalHotKeyEvent, GlobalHotKeyManager, HotKeyState};
use island::{Island, Mood};
use serde::{Deserialize, Serialize};
use settings::{Settings, Switches, Window};
use tray::{Ask, Only, Tray};

const MAX_LINES: usize = 200;
const PROBLEM: Color32 = Color32::from_rgb(255, 160, 120);
const BRIGHT: Color32 = Color32::from_rgb(238, 246, 250);
const FAINT: Color32 = Color32::from_rgb(168, 182, 194);

const WIDTH: f32 = 640.0;
const BAR: f32 = 54.0;
const MAX_BELOW: f32 = 260.0;
/// A click on the icon by the clock counts as "while using the bar" for this long after.
const JUST_NOW: Duration = Duration::from_millis(600);
/// How long the latest reply stays under the bar.
const FRESH: Duration = Duration::from_secs(15);

/// What has been opened under the bar.
#[derive(Clone, Copy, PartialEq)]
enum Below {
    Nothing,
    Options,
    Replies,
}

impl Below {
    fn toggled(self, other: Self) -> Self {
        if self == other { Self::Nothing } else { other }
    }
}

/// Choices made in the window, kept for next time in app-state.json.
#[derive(Serialize, Deserialize)]
#[serde(default)]
struct Choices {
    shortcut_on: bool,
    /// Off until it's ticked, because it keeps the microphone open.
    wake_on: bool,
    island_on: bool,
    /// Empty until it's changed in the app. Until then settings.toml decides.
    speak: Option<bool>,
}

impl Default for Choices {
    fn default() -> Self {
        Self {
            shortcut_on: true,
            wake_on: false,
            island_on: true,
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
    /// Whether it is really listening for the trigger word, as opposed to being asked to.
    waking: bool,
    wake_word: String,
    missed_file: PathBuf,
    island: Island,
    window: Window,
    tray: Tray,
    /// Whether the bar has the keyboard, and when it last lost it.
    focused: bool,
    unfocused: Option<Instant>,
    /// Let go of the shortcut while a new one is being chosen.
    capturing: bool,
    lines: Vec<Line>,
    /// The latest reply shows under the bar until then.
    fresh_until: Option<Instant>,
    below: Below,
    height: f32,
    /// Windows blurs what is behind the window, so the glass can be clearer.
    blurred: bool,
    typed: String,
    shortcut_name: String,
    shortcut: Option<HotKey>, // set while it is registered with Windows
    hotkeys: Option<GlobalHotKeyManager>,
}

impl App {
    fn new(context: &egui::Context, folder: PathBuf, blurred: bool, only: Only) -> Self {
        let choices = Choices::load(&folder.join("app-state.json"));
        let mut app = Self {
            folder,
            choices,
            bridge: None,
            state: State::Stopped,
            speak: false,
            test_mode: false,
            waking: false,
            wake_word: "Vesper".into(),
            missed_file: PathBuf::new(),
            island: Island::default(),
            window: Window::default(),
            tray: Tray::new(context, only),
            focused: false,
            unfocused: None,
            capturing: false,
            lines: Vec::new(),
            fresh_until: None,
            below: Below::Nothing,
            height: BAR,
            blurred,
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
        // Name the main window, or this would redraw whichever one was being drawn just then.
        let wake = context.clone();
        match Bridge::start(&self.folder, move || {
            wake.request_repaint_of(egui::ViewportId::ROOT)
        }) {
            Ok(bridge) => {
                // This runs as soon as the shortcut is pressed, even when the window is minimised.
                let sender = bridge.sender.clone();
                GlobalHotKeyEvent::set_event_handler(Some(move |event: GlobalHotKeyEvent| {
                    if event.state() == HotKeyState::Pressed {
                        sender.microphone();
                    }
                }));
                self.window.running(Some(bridge.sender.clone()));
                self.state = State::Loading;
                self.bridge = Some(bridge);
            }
            Err(problem) => self.add(Who::Problem, problem, String::new()),
        }
    }

    fn stop(&mut self) {
        self.release_shortcut();
        self.window.running(None);
        self.bridge = None;
        self.state = State::Stopped;
        self.waking = false;
    }

    fn add(&mut self, who: Who, text: String, detail: String) {
        if self.lines.len() == MAX_LINES {
            self.lines.remove(0);
        }
        self.lines.push(Line { who, text, detail });
        self.fresh_until = Some(Instant::now() + FRESH);
    }

    fn handle_events(&mut self) {
        while let Some(event) = self.bridge.as_ref().and_then(|b| b.events.try_recv().ok()) {
            match event {
                Event::Ready {
                    settings,
                    speak,
                    missed_file,
                } => {
                    self.missed_file = missed_file;
                    self.speak = self.choices.speak.unwrap_or(speak);
                    if let Some(bridge) = &self.bridge {
                        bridge.sender.speak(self.speak);
                        bridge.sender.test_mode(self.test_mode);
                        bridge.sender.wake(self.choices.wake_on);
                    }
                    self.use_settings(settings, false);
                }
                Event::Saved { settings } => self.use_settings(settings, true),
                Event::Refused { text } => self.window.problem(text),
                Event::Apps { installed, open } => self.window.apps(installed, open),
                Event::State { state } => self.state = state,
                Event::Level { level } => self.island.hear(level),
                Event::Wake { on } => self.waking = on,
                Event::You { text } => {
                    self.island.show_text(&text);
                    self.add(Who::You, text, String::new());
                }
                Event::Reply { text, detail } => {
                    self.island.show_text(text.trim());
                    self.add(Who::Assistant, text.trim().into(), detail);
                }
                Event::Problem { text, detail } => {
                    self.island.show_problem(&text);
                    self.add(Who::Problem, text, detail);
                }
                Event::Ended { reason } => {
                    self.stop();
                    self.add(Who::Problem, "The assistant stopped.".into(), reason);
                }
            }
        }
    }

    // ---------- The keyboard shortcut ----------

    fn use_settings(&mut self, settings: Settings, saved: bool) {
        self.wake_word = settings.wake_word.clone();
        self.shortcut_name = settings.shortcut.clone();
        self.window.in_use(settings, saved);
        self.update_shortcut();
    }

    /// Register it with Windows, or let go of it.
    fn update_shortcut(&mut self) {
        self.release_shortcut();
        if !self.choices.shortcut_on || self.capturing || self.shortcut_name.is_empty() {
            return;
        }
        let name = self.shortcut_name.clone();
        let problem = match HotKey::from_str(&name) {
            Err(_) => "It isn't one I understand.",
            Ok(hotkey) => match self.hotkeys.as_ref().map(|hotkeys| hotkeys.register(hotkey)) {
                Some(Ok(())) => {
                    self.shortcut = Some(hotkey);
                    return;
                }
                _ => "Another program may be using it.",
            },
        };
        let text = format!("I couldn't turn on {}. {problem}", settings::pretty(&name));
        self.window.problem(format!("{text} Choose a different one."));
        self.add(
            Who::Problem,
            text,
            "Choose a different one in the settings.".into(),
        );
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

    // ---------- The switches, which are in the bar's options and the settings window ----------

    fn switches(&self) -> Switches {
        Switches {
            wake: self.choices.wake_on,
            shortcut: self.choices.shortcut_on,
            island: self.choices.island_on,
            speak: self.speak,
            test_mode: self.test_mode,
        }
    }

    fn switch(&mut self, new: Switches) {
        let old = self.switches();
        self.choices.wake_on = new.wake;
        self.choices.shortcut_on = new.shortcut;
        self.choices.island_on = new.island;
        self.speak = new.speak;
        self.test_mode = new.test_mode;
        if new.speak != old.speak {
            self.choices.speak = Some(new.speak);
        }
        if let Some(bridge) = &self.bridge {
            if new.wake != old.wake {
                bridge.sender.wake(new.wake);
            }
            if new.speak != old.speak {
                bridge.sender.speak(new.speak);
            }
            if new.test_mode != old.test_mode {
                bridge.sender.test_mode(new.test_mode);
            }
        }
        if new.shortcut != old.shortcut {
            self.update_shortcut();
        }
        self.save_choices();
    }

    // ---------- The icon by the clock ----------

    fn show(&self, context: &egui::Context) {
        context.send_viewport_cmd(egui::ViewportCommand::Visible(true));
        context.send_viewport_cmd(egui::ViewportCommand::Minimized(false));
        context.send_viewport_cmd(egui::ViewportCommand::Focus);
    }

    /// Into the icon by the clock, if there is one.
    fn hide(&self, context: &egui::Context) {
        context.send_viewport_cmd(if self.tray.is_there() {
            egui::ViewportCommand::Visible(false)
        } else {
            egui::ViewportCommand::Minimized(true)
        });
    }

    fn handle_tray(&mut self, context: &egui::Context) {
        let focused = context.input(|input| input.focused);
        if self.focused && !focused {
            self.unfocused = Some(Instant::now());
        }
        self.focused = focused;
        while let Some(ask) = self.tray.next() {
            match ask {
                Ask::Show => self.show(context),
                // Clicking the icon takes the focus away from the bar just before this.
                Ask::Switch if focused || self.unfocused.is_some_and(|at| at.elapsed() < JUST_NOW) => {
                    self.hide(context)
                }
                Ask::Switch => self.show(context),
                Ask::Listen => {
                    let now = self.switches();
                    self.switch(Switches {
                        wake: !now.wake,
                        ..now
                    });
                }
                Ask::Settings => self.window.open(context, &self.missed_file),
                Ask::Close => context.send_viewport_cmd(egui::ViewportCommand::Close),
            }
            self.unfocused = None;
        }
        self.tray.listening(&self.wake_word, self.choices.wake_on);
    }

    // ---------- The window ----------

    /// The bar itself: the ring, the box to type in, and two buttons.
    fn bar(&mut self, ui: &mut egui::Ui) {
        let sender = self.bridge.as_ref().map(|bridge| bridge.sender.clone());
        ui.add_space(12.0);
        if self.ring_button(ui).clicked() {
            match &sender {
                Some(sender) => sender.microphone(),
                None => self.start(&ui.ctx().clone()),
            }
        }
        ui.add_space(6.0);
        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
            ui.add_space(12.0);
            if icon_button(
                ui,
                "Options",
                self.below == Below::Options,
                |painter, centre, colour| {
                    for step in [-6.0, 0.0, 6.0] {
                        painter.circle_filled(centre + egui::vec2(step, 0.0), 2.0, colour);
                    }
                },
            ) {
                self.below = self.below.toggled(Below::Options);
            }
            if icon_button(
                ui,
                "Replies",
                self.below == Below::Replies,
                |painter, centre, colour| {
                    let points = [(-5.0, -2.5), (0.0, 2.5), (5.0, -2.5)];
                    let points = points.map(|(x, y)| centre + egui::vec2(x, y)).to_vec();
                    painter.add(egui::Shape::line(points, egui::Stroke::new(2.0, colour)));
                },
            ) {
                self.below = self.below.toggled(Below::Replies);
            }
            let hint = match self.state {
                State::Loading => "Loading, this can take a minute or two...",
                State::Idle if self.waking => "Ask me anything, or say my name",
                State::Idle => "Ask me anything",
                State::Listening => "Listening... click the ring to send",
                State::Awake => "Yes?",
                State::Dictating => "Typing what you say. Say \"stop dictating\" to end",
                State::Thinking => "Thinking...",
                State::Stopped => "Not running. Click the ring to start",
            };
            let field = egui::TextEdit::singleline(&mut self.typed)
                .hint_text(RichText::new(hint).color(FAINT).size(18.0))
                .font(egui::FontId::proportional(18.0))
                .text_color(BRIGHT)
                .frame(egui::Frame::NONE)
                .desired_width(f32::INFINITY);
            let field = ui.add(field);
            let enter = field.lost_focus() && ui.input(|input| input.key_pressed(egui::Key::Enter));
            if enter && !self.typed.trim().is_empty() {
                if let Some(sender) = &sender {
                    sender.text(self.typed.trim());
                    self.typed.clear();
                }
                field.request_focus();
            }
        });
    }

    /// The same ring as the island. It shows what Vesper is doing, and starts and stops listening.
    fn ring_button(&self, ui: &mut egui::Ui) -> egui::Response {
        let (area, response) = ui.allocate_exact_size(egui::vec2(36.0, 36.0), egui::Sense::click());
        let name = match self.state {
            State::Stopped => "Start",
            State::Listening | State::Dictating => "Stop listening",
            _ => "Listen",
        };
        response.widget_info(|| egui::WidgetInfo::labeled(egui::Role::Button, true, name));
        let mood = match self.state {
            State::Idle | State::Stopped => Mood::Quiet,
            State::Listening | State::Awake | State::Dictating => Mood::Listening,
            State::Loading | State::Thinking => Mood::Thinking,
        };
        if mood != Mood::Quiet {
            ui.ctx().request_repaint_after(island::FRAME);
        }
        let time = ui.input(|input| input.time) as f32;
        let size = if response.hovered() { 18.0 } else { 17.0 };
        island::ring(ui.painter(), area.center(), size, mood, self.island.level(), time);
        response
    }

    fn options(&mut self, ui: &mut egui::Ui) {
        ui.horizontal_wrapped(|ui| {
            let before = self.switches();
            let mut switches = before;
            let wake = format!("Listen for \"{}\" (keeps the microphone open)", self.wake_word);
            ui.checkbox(&mut switches.wake, wake);
            ui.checkbox(&mut switches.test_mode, "Test mode");
            if switches != before {
                self.switch(switches);
            }
        });
        ui.add_space(4.0);
        ui.horizontal(|ui| {
            if ui.button("Settings").clicked() {
                self.below = Below::Nothing;
                self.window.open(ui.ctx(), &self.missed_file);
            }
            let restart = if self.bridge.is_some() { "Restart" } else { "Start" };
            if ui.button(restart).clicked() {
                self.start(&ui.ctx().clone());
            }
            if ui.button("Minimise").clicked() {
                self.below = Below::Nothing;
                self.hide(ui.ctx());
            }
            if ui.button("Close Vesper").clicked() {
                ui.ctx().send_viewport_cmd(egui::ViewportCommand::Close);
            }
        });
    }

    /// Everything said so far, or just the latest request and its replies.
    fn replies(&self, ui: &mut egui::Ui, all: bool) {
        let latest = self
            .lines
            .iter()
            .rposition(|line| matches!(line.who, Who::You))
            .unwrap_or(0);
        let lines = if all {
            &self.lines[..]
        } else {
            &self.lines[latest..]
        };
        if lines.is_empty() {
            ui.label("Try \"open Spotify\", \"turn it down\" or \"set a 10 minute timer\".");
        }
        for line in lines {
            let text = match line.who {
                Who::You => RichText::new(&line.text).color(FAINT),
                Who::Assistant => RichText::new(&line.text).color(BRIGHT).size(15.0),
                Who::Problem => RichText::new(&line.text).color(PROBLEM).size(15.0),
            };
            ui.label(text);
            if !line.detail.is_empty() {
                ui.label(RichText::new(&line.detail).small().color(FAINT));
            }
            ui.add_space(2.0);
        }
    }

    /// What is under the bar at the moment, if anything. Returns its height.
    fn under_bar(&mut self, ui: &mut egui::Ui) -> f32 {
        let now = Instant::now();
        let fresh = self.fresh_until.filter(|until| *until > now);
        if self.below == Below::Nothing {
            let Some(until) = fresh else { return 0.0 };
            ui.ctx().request_repaint_after(until - now);
        }
        let inside = ui
            .max_rect()
            .with_min_y(ui.max_rect().top() + BAR)
            .shrink2(egui::vec2(18.0, 10.0));
        let mut height = 0.0;
        ui.scope_builder(egui::UiBuilder::new().max_rect(inside), |ui| {
            let shown = egui::ScrollArea::vertical()
                .max_height(MAX_BELOW)
                .min_scrolled_height(MAX_BELOW)
                .stick_to_bottom(true)
                .auto_shrink([false, true])
                .show(ui, |ui| match self.below {
                    Below::Options => self.options(ui),
                    Below::Replies => self.replies(ui, true),
                    Below::Nothing => self.replies(ui, false),
                });
            height = shown.content_size.y.min(MAX_BELOW) + 20.0;
        });
        height
    }
}

/// A button with a drawn icon. Its name is for screen readers.
fn icon_button(
    ui: &mut egui::Ui,
    name: &str,
    on: bool,
    draw: impl Fn(&egui::Painter, egui::Pos2, Color32),
) -> bool {
    let (area, response) = ui.allocate_exact_size(egui::vec2(30.0, 30.0), egui::Sense::click());
    response.widget_info(|| egui::WidgetInfo::selected(egui::Role::Button, true, on, name));
    if on || response.hovered() {
        ui.painter()
            .rect_filled(area, 8.0, Color32::from_white_alpha(if on { 36 } else { 20 }));
    }
    draw(ui.painter(), area.center(), BRIGHT);
    response.clicked()
}

impl eframe::App for App {
    fn logic(&mut self, context: &egui::Context, _frame: &mut eframe::Frame) {
        self.handle_events();
        let (changed, capturing) = self.window.sync(context, self.switches());
        if let Some(switches) = changed {
            self.switch(switches);
        }
        if capturing != self.capturing {
            self.capturing = capturing;
            self.update_shortcut();
        }
        self.handle_tray(context);
        self.island
            .update(context, self.choices.island_on, self.state, self.waking);
    }

    fn ui(&mut self, ui: &mut egui::Ui, _frame: &mut eframe::Frame) {
        let window = ui.max_rect();
        glass::panel(ui.painter(), window, glass::CORNER, self.blurred);
        // Drag it by any empty part.
        let background = ui.interact(window, ui.scope_id().with("background"), egui::Sense::drag());
        if background.drag_started() {
            ui.ctx().send_viewport_cmd(egui::ViewportCommand::StartDrag);
        }
        let bar = egui::Rect::from_min_size(window.min, egui::vec2(window.width(), BAR));
        let layout = egui::Layout::left_to_right(egui::Align::Center);
        ui.scope_builder(egui::UiBuilder::new().max_rect(bar).layout(layout), |ui| {
            self.bar(ui)
        });
        let height = BAR + self.under_bar(ui);
        if height > BAR {
            glass::divider(ui.painter(), window, BAR);
        }
        // Grow and shrink to fit.
        if (height - self.height).abs() > 0.5 {
            self.height = height;
            ui.ctx()
                .send_viewport_cmd(egui::ViewportCommand::InnerSize(egui::vec2(WIDTH, height)));
        }
        self.island.show(ui.ctx());
        self.window.show(ui.ctx());
    }

    /// Clear, so that what is behind the glass can be seen.
    fn clear_color(&self, _visuals: &egui::Visuals) -> [f32; 4] {
        [0.0; 4]
    }

    fn on_exit(&mut self, _gl: Option<&eframe::glow::Context>) {
        self.stop();
    }
}

fn main() -> eframe::Result {
    let here = std::env::current_exe().unwrap_or_default();
    let Some(only) = Only::new(&here) else {
        return Ok(()); // the one that is already running shows itself
    };
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([WIDTH, BAR])
            .with_decorations(false)
            .with_resizable(false)
            .with_icon(tray::icon())
            // The island can only be see-through if the main window allows it too.
            .with_transparent(true),
        centered: true,
        ..Default::default()
    };
    eframe::run_native(
        "Vesper",
        options,
        Box::new(move |creation| {
            let folder = bridge::find_folder(&here)
                .ok_or("Keep this program inside the pc-assistant folder, next to assistant.py.")?;
            glass::style(&creation.egui_ctx);
            let blurred = glass::blur(creation);
            Ok(Box::new(App::new(&creation.egui_ctx, folder, blurred, only)))
        }),
    )
}
