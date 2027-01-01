//! The floating island: a glowing ring at the top of the main screen that opens out to
//! show what Vesper is doing. It never takes focus, and clicks go straight through it.
//!
//! Its window keeps one size and is see-through. Only what is drawn in it changes, and
//! it is only redrawn while something moves, so that it costs games next to nothing.

use std::collections::VecDeque;
use std::f32::consts::TAU;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use eframe::egui::{
    self, Align2, Color32, FontId, Painter, Pos2, Rect, Shape, Stroke, ViewportBuilder, ViewportCommand,
    ViewportId, pos2, vec2,
};

use crate::bridge::State;
use crate::glass;

const TITLE: &str = "Vesper island";
const SIZE: egui::Vec2 = vec2(680.0, 60.0);
const TEXT_TIME: Duration = Duration::from_secs(6);
pub const FRAME: Duration = Duration::from_millis(33);
/// How long Windows takes to slide the island's window into place.
const SETTLE: Duration = Duration::from_millis(300);
const MAX_CHARS: usize = 60;

const RING: f32 = 17.0;
const HEIGHT: f32 = 42.0;
const BARS: usize = 22;

const CYAN: Color32 = Color32::from_rgb(70, 215, 255);
const GOLD: Color32 = Color32::from_rgb(255, 190, 80);
const RED: Color32 = Color32::from_rgb(255, 95, 70);

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub enum Mood {
    /// Nothing is going on, or only the trigger word is being listened for. Dim and still.
    #[default]
    Quiet,
    Listening,
    Thinking,
    Talking,
    Problem,
}

#[derive(Default)]
pub struct Island {
    text: Option<(String, Mood, Instant)>,
    view: Option<View>,
    face: Arc<Mutex<Face>>,
}

/// Everything the island's window needs to draw itself.
#[derive(Default)]
struct Face {
    view: View,
    levels: VecDeque<f32>,
    width: f32,
    /// When its window opened.
    opened: Option<Instant>,
}

#[derive(Clone, Debug, Default, PartialEq)]
struct View {
    mood: Mood,
    /// Small words before the text. With no text either, only the ring is shown.
    label: &'static str,
    text: String,
}

impl Island {
    /// Show this for a few seconds.
    pub fn show_text(&mut self, text: &str) {
        self.text = Some((shorten(text), Mood::Talking, Instant::now() + TEXT_TIME));
    }

    pub fn show_problem(&mut self, text: &str) {
        self.text = Some((shorten(text), Mood::Problem, Instant::now() + TEXT_TIME));
    }

    /// How loud the microphone is, from 0 to 1.
    pub fn hear(&self, level: f32) {
        let mut face = self.face.lock().unwrap();
        if face.levels.len() == BARS {
            face.levels.pop_front();
        }
        face.levels.push_back(level.clamp(0.0, 1.0));
    }

    pub fn level(&self) -> f32 {
        self.face.lock().unwrap().levels.back().copied().unwrap_or(0.0)
    }

    /// Work out what to show. `waking` is whether the microphone is open for the trigger word.
    pub fn update(&mut self, context: &egui::Context, on: bool, state: State, waking: bool) {
        let now = Instant::now();
        self.text.take_if(|(_, _, until)| *until <= now);
        if let Some((_, _, until)) = &self.text {
            context.request_repaint_after(*until - now);
        }
        let text = self.text.as_ref().map(|(text, mood, _)| (text.as_str(), *mood));
        let view = view(state, text, waking).filter(|_| on);
        if view == self.view {
            return;
        }
        let mut face = self.face.lock().unwrap();
        match &view {
            Some(view) => {
                if view.mood != Mood::Listening {
                    face.levels.clear();
                }
                face.view = view.clone();
            }
            None => *face = Face::default(),
        }
        self.view = view;
        context.request_repaint_of(ViewportId::from_hash_of(TITLE));
        // Opening and closing the island needs one frame of the main window, even while
        // that's minimised. Only ask on a change, as asking draws a frame each time.
        context.send_viewport_cmd(ViewportCommand::RequestPaintWhileHidden);
    }

    /// Call whenever the main window is drawn. The island closes if this shows nothing.
    pub fn show(&self, context: &egui::Context) {
        if self.view.is_none() {
            return;
        }
        let id = ViewportId::from_hash_of(TITLE);
        let mut window = ViewportBuilder::default()
            .with_title(TITLE)
            .with_inner_size(SIZE)
            .with_decorations(false)
            .with_transparent(true)
            .with_always_on_top()
            .with_mouse_passthrough(true)
            .with_taskbar(false)
            .with_active(false)
            .with_resizable(false);
        if cfg!(not(windows))
            && let Some(screen) = context.input(|input| input.viewport().monitor_size)
        {
            window = window.with_position(pos2((screen.x - SIZE.x) / 2.0, 8.0));
        }
        let face = self.face.clone();
        context.show_viewport_deferred(id, window, move |ui, _| {
            settle_window();
            draw(ui, &mut face.lock().unwrap());
        });
    }
}

/// What to show, if anything. The quiet ring stays while the microphone is open for the
/// trigger word, so that it's never open without a sign of it.
fn view(state: State, text: Option<(&str, Mood)>, waking: bool) -> Option<View> {
    let (mood, label, words) = match (state, text) {
        (State::Listening, _) => (Mood::Listening, "LISTENING", ""),
        (State::Awake, _) => (Mood::Listening, "AT YOUR SERVICE", ""),
        (State::Dictating, text) => (Mood::Listening, "DICTATING", text.map_or("", |(words, _)| words)),
        (State::Thinking, text) => (Mood::Thinking, "THINKING", text.map_or("", |(words, _)| words)),
        (_, Some((words, Mood::Problem))) => (Mood::Problem, "PROBLEM", words),
        (_, Some((words, mood))) => (mood, "VESPER", words),
        (_, None) if waking => (Mood::Quiet, "", ""),
        _ => return None,
    };
    Some(View {
        mood,
        label,
        text: words.to_owned(),
    })
}

fn shorten(text: &str) -> String {
    let line = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if line.chars().count() <= MAX_CHARS {
        return line;
    }
    let start: String = line.chars().take(MAX_CHARS - 3).collect();
    format!("{}...", start.trim_end())
}

// ---------- Drawing ----------

fn draw(ui: &mut egui::Ui, face: &mut Face) {
    // Windows slides a new window into place, so stay clear until that is over, then fade in.
    let open = face.opened.get_or_insert_with(Instant::now).elapsed();
    let fade = open.saturating_sub(SETTLE).as_secs_f32() / 0.15;
    if fade < 1.0 {
        ui.set_opacity(fade);
        ui.ctx().request_repaint_after(FRAME);
    }
    let painter = ui.painter().clone();
    let (time, step) = ui.input(|input| (input.time as f32, input.stable_dt.min(0.1)));
    let mood = face.view.mood;
    let colour = mood.colour();
    let level = face.levels.back().copied().unwrap_or(0.0);

    let label = painter.layout_no_wrap(face.view.label.into(), FontId::monospace(10.0), colour);
    let text = painter.layout_no_wrap(face.view.text.clone(), FontId::proportional(15.0), crate::BRIGHT);
    let bars = mood == Mood::Listening;
    let gap = if text.text().is_empty() { 0.0 } else { 10.0 };
    let words = label.size().x + gap + text.size().x + if bars { BARS as f32 * 5.0 + 14.0 } else { 0.0 };
    let target = match mood {
        Mood::Quiet => HEIGHT,
        _ => (HEIGHT + words + 24.0).min(SIZE.x - 8.0),
    };

    // Glide open and shut.
    face.width = if face.width == 0.0 { HEIGHT } else { face.width };
    face.width += (target - face.width) * (1.0 - (-14.0 * step).exp());
    let moving = (target - face.width).abs() > 0.5;
    if !moving {
        face.width = target;
    }
    if moving || mood != Mood::Quiet {
        ui.ctx().request_repaint_after(FRAME);
    }

    let area = Rect::from_center_size(ui.max_rect().center(), vec2(face.width, HEIGHT));
    glass::panel(&painter, area, HEIGHT / 2.0, false);
    let centre = pos2(area.left() + HEIGHT / 2.0, area.center().y);
    ring(&painter, centre, RING, mood, level, time);
    if face.width <= HEIGHT {
        return;
    }

    let inside = Rect::from_min_max(
        pos2(area.left() + HEIGHT + 2.0, area.top()),
        area.right_bottom() - vec2(14.0, 0.0),
    );
    let painter = painter.with_clip_rect(inside);
    let start = Align2::LEFT_CENTER
        .anchor_size(inside.left_center(), label.size())
        .min;
    let after = inside.left_center() + vec2(label.size().x + gap, 0.0);
    painter.galley(start, label, colour);
    painter.galley(
        Align2::LEFT_CENTER.anchor_size(after, text.size()).min,
        text,
        crate::BRIGHT,
    );
    if bars {
        for (index, level) in face.levels.iter().rev().enumerate() {
            let x = inside.right() - 2.0 - index as f32 * 5.0;
            let half = 1.5 + level * 12.0;
            let fade = 1.0 - index as f32 / BARS as f32;
            let line = [pos2(x, area.center().y - half), pos2(x, area.center().y + half)];
            painter.line_segment(line, Stroke::new(2.5, colour.gamma_multiply(0.25 + 0.75 * fade)));
        }
    }
}

impl Mood {
    fn colour(self) -> Color32 {
        match self {
            Mood::Thinking => GOLD,
            Mood::Problem => RED,
            _ => CYAN,
        }
    }
}

/// The glowing ring. `size` is its radius.
pub fn ring(painter: &Painter, centre: Pos2, size: f32, mood: Mood, level: f32, time: f32) {
    let quiet = mood == Mood::Quiet;
    let strength = if quiet { 0.6 } else { 1.0 };
    let colour = mood.colour().gamma_multiply(strength);
    let (spin, beat) = match mood {
        Mood::Quiet => (0.0, 0.0),
        Mood::Listening => (time * 0.9, level),
        Mood::Thinking => (time * 4.0, 0.5 + 0.5 * (time * 9.0).sin()),
        Mood::Talking => (
            time * 1.2,
            (0.5 + 0.5 * (time * 7.0).sin()) * (0.6 + 0.4 * (time * 3.1).sin()),
        ),
        Mood::Problem => (0.0, 0.5 + 0.5 * (time * 6.0).sin()),
    };

    for step in 1..=5 {
        let radius = size * (0.3 + 0.12 * step as f32) + beat * size * 0.15;
        painter.circle_filled(centre, radius, colour.gamma_multiply(0.05 + 0.03 * beat));
    }

    // The outer edge, with marks like a dial.
    painter.circle_stroke(centre, size, Stroke::new(1.0, colour.gamma_multiply(0.55)));
    for mark in 0..24 {
        let angle = mark as f32 / 24.0 * TAU - spin * 0.15;
        let long = mark % 3 == 0;
        let line = [
            at(centre, size * if long { 0.85 } else { 0.92 }, angle),
            at(centre, size, angle),
        ];
        painter.line_segment(
            line,
            Stroke::new(1.0, colour.gamma_multiply(if long { 0.9 } else { 0.4 })),
        );
    }
    // Two sets of arcs turning against each other.
    for part in 0..3 {
        arc(
            painter,
            centre,
            size * 0.72,
            spin + part as f32 / 3.0 * TAU,
            TAU * 0.22,
            size * 0.1,
            colour,
        );
    }
    for part in 0..2 {
        let from = -spin * 1.6 + part as f32 / 2.0 * TAU;
        arc(
            painter,
            centre,
            size * 0.52,
            from,
            TAU * 0.3,
            size * 0.065,
            colour.gamma_multiply(0.8),
        );
    }
    // The core.
    let core = size * (0.2 + 0.16 * beat);
    painter.circle_filled(centre, core * 1.5, colour.gamma_multiply(0.3));
    painter.circle_filled(centre, core, colour);
    painter.circle_filled(
        centre,
        core * 0.55,
        Color32::WHITE.gamma_multiply(0.85 * strength),
    );
}

fn at(centre: Pos2, radius: f32, angle: f32) -> Pos2 {
    centre + radius * vec2(angle.cos(), angle.sin())
}

fn arc(painter: &Painter, centre: Pos2, radius: f32, from: f32, length: f32, width: f32, colour: Color32) {
    let points = (0..=16)
        .map(|step| at(centre, radius, from + length * step as f32 / 16.0))
        .collect();
    glow_line(painter, points, width, colour);
}

fn glow_line(painter: &Painter, points: Vec<Pos2>, width: f32, colour: Color32) {
    for (extra, strength) in [(width * 2.0, 0.12), (width, 0.25)] {
        painter.add(Shape::line(
            points.clone(),
            Stroke::new(width + extra, colour.gamma_multiply(strength)),
        ));
    }
    painter.add(Shape::line(points, Stroke::new(width, colour)));
}

// ---------- The window ----------

/// Put the window at the top centre of the main screen, without giving it focus.
/// Windows uses real pixels here, so this is right whatever each screen's scaling is.
#[cfg(windows)]
fn settle_window() {
    use windows_sys::Win32::Foundation::RECT;
    use windows_sys::Win32::Graphics::Dwm::{
        DWMNCRP_DISABLED, DWMWA_NCRENDERING_POLICY, DWMWA_TRANSITIONS_FORCEDISABLED,
        DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_DONOTROUND, DwmSetWindowAttribute,
    };
    use windows_sys::Win32::Graphics::Gdi::{CreateRectRgn, SetWindowRgn};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        FindWindowW, GWL_EXSTYLE, GetSystemMetrics, GetWindowLongPtrW, GetWindowRect, HWND_TOPMOST,
        SM_CXSCREEN, SWP_NOACTIVATE, SWP_NOSIZE, SetWindowLongPtrW, SetWindowPos, WS_EX_NOACTIVATE,
    };

    let title: Vec<u16> = TITLE.encode_utf16().chain([0]).collect();
    let mut area = RECT {
        left: 0,
        top: 0,
        right: 0,
        bottom: 0,
    };
    // SAFETY: plain Win32 calls on our own window. The title ends in a zero, and `area`
    // is a valid place to write to. These window settings are 4 bytes long.
    unsafe {
        let window = FindWindowW(std::ptr::null(), title.as_ptr());
        if window.is_null() || GetWindowRect(window, &mut area) == 0 {
            return;
        }
        let style = GetWindowLongPtrW(window, GWL_EXSTYLE);
        let new = style & WS_EX_NOACTIVATE as isize == 0;
        if new {
            SetWindowLongPtrW(window, GWL_EXSTYLE, style | WS_EX_NOACTIVATE as isize);
            // Windows 11 gives every window a shadow and round corners, which would show
            // as a faint box around the pill. It would also slide the window in from the side.
            for (setting, value) in [
                (DWMWA_NCRENDERING_POLICY, DWMNCRP_DISABLED),
                (DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_DONOTROUND),
                (DWMWA_TRANSITIONS_FORCEDISABLED, 1),
            ] {
                DwmSetWindowAttribute(window, setting as u32, (&raw const value).cast(), 4);
            }
        }
        let left = (GetSystemMetrics(SM_CXSCREEN) - (area.right - area.left)) / 2;
        let moved = (area.left, area.top) != (left, 8);
        if moved {
            SetWindowPos(window, HWND_TOPMOST, left, 8, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE);
        }
        if new || moved {
            // It still leaves a grey line along the edge, so cut off the outermost pixels.
            // Windows owns the region from here on.
            let (width, height) = (area.right - area.left, area.bottom - area.top);
            SetWindowRgn(window, CreateRectRgn(1, 1, width - 1, height - 1), 1);
        }
    }
}

#[cfg(not(windows))]
fn settle_window() {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shows_only_when_there_is_something_to_say() {
        let noted = Some(("Noted.", Mood::Talking));
        assert_eq!(view(State::Idle, None, false), None);
        assert_eq!(view(State::Loading, None, false), None);
        assert_eq!(view(State::Idle, noted, false).unwrap().text, "Noted.");
        assert_eq!(
            view(State::Listening, noted, false).unwrap().mood,
            Mood::Listening
        );
        assert_eq!(
            view(State::Idle, Some(("No", Mood::Problem)), true).unwrap().mood,
            Mood::Problem
        );
    }

    #[test]
    fn always_shows_an_open_microphone() {
        for state in [
            State::Loading,
            State::Idle,
            State::Listening,
            State::Awake,
            State::Dictating,
            State::Thinking,
        ] {
            assert!(view(state, None, true).is_some(), "{state:?}");
        }
        assert_eq!(view(State::Idle, None, true).unwrap().mood, Mood::Quiet);
    }

    #[test]
    fn shortens_long_text() {
        assert_eq!(shorten("  two\n lines "), "two lines");
        let long = shorten(&"é".repeat(200));
        assert_eq!(long.chars().count(), MAX_CHARS);
        assert!(long.ends_with("..."));
    }
}
