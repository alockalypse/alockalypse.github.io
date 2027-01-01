//! The icon by the clock, and keeping to one Vesper at a time. Windows only.
//! Everything here only passes an `Ask` on to the main window, which does the work.

use std::sync::mpsc::{Receiver, Sender, channel};

use eframe::egui;

const PICTURE: &[u8] = include_bytes!("../vesper-64.png");

#[derive(Clone, Copy, Debug, PartialEq)]
#[cfg_attr(not(windows), allow(dead_code))]
pub enum Ask {
    /// The icon was clicked: show the bar, or hide it if it's in use.
    Switch,
    Show,
    Listen,
    Settings,
    Close,
}

pub fn icon() -> egui::IconData {
    eframe::icon_data::from_png_bytes(PICTURE).expect("the picture is part of the program")
}

/// Sends an `Ask` and wakes the main window to read it.
#[derive(Clone)]
#[cfg_attr(not(windows), allow(dead_code))]
struct Asker(Sender<Ask>, egui::Context);

#[cfg_attr(not(windows), allow(dead_code))]
impl Asker {
    fn ask(&self, ask: Ask) {
        let _ = self.0.send(ask);
        self.1.request_repaint_of(egui::ViewportId::ROOT);
    }
}

pub struct Tray {
    asks: Receiver<Ask>,
    #[cfg(windows)]
    parts: Option<windows::Parts>,
}

impl Tray {
    pub fn new(context: &egui::Context, only: Only) -> Self {
        let (sender, asks) = channel();
        let asker = Asker(sender, context.clone());
        only.show_when_opened_again(asker.clone());
        #[cfg(windows)]
        return Self {
            asks,
            parts: windows::Parts::new(asker),
        };
        #[cfg(not(windows))]
        Self { asks }
    }

    pub fn next(&self) -> Option<Ask> {
        self.asks.try_recv().ok()
    }

    /// Without an icon to bring it back, the bar mustn't be hidden.
    #[cfg(windows)]
    pub fn is_there(&self) -> bool {
        self.parts.is_some()
    }

    #[cfg(not(windows))]
    pub fn is_there(&self) -> bool {
        false
    }

    /// Keep the menu's tick the same as the switch.
    #[cfg(windows)]
    pub fn listening(&mut self, word: &str, on: bool) {
        if let Some(parts) = &mut self.parts {
            parts.listening(word, on);
        }
    }

    #[cfg(not(windows))]
    pub fn listening(&mut self, _word: &str, _on: bool) {}
}

#[cfg(windows)]
pub use windows::Only;

#[cfg(windows)]
mod windows {
    use std::path::Path;
    use std::sync::Arc;

    use tray_icon::menu::{CheckMenuItem, Menu, MenuEvent, MenuItem, PredefinedMenuItem};
    use tray_icon::{Icon, MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent};
    use windows_sys::Win32::Foundation::{ERROR_ALREADY_EXISTS, GetLastError, HANDLE, WAIT_OBJECT_0};
    use windows_sys::Win32::System::Threading::{CreateEventW, INFINITE, SetEvent, WaitForSingleObject};
    use windows_sys::Win32::UI::WindowsAndMessaging::{ASFW_ANY, AllowSetForegroundWindow};

    use super::{Ask, Asker};

    pub struct Parts {
        listen: CheckMenuItem,
        shown: (String, bool),
        _icon: TrayIcon, // it goes away when this is dropped
    }

    impl Parts {
        pub fn new(asker: Asker) -> Option<Self> {
            let item = |name, text| MenuItem::with_id(name, text, true, None);
            let listen = CheckMenuItem::with_id("listen", "Listen", true, false, None);
            let menu = Menu::new();
            menu.append(&item("show", "Show Vesper")).ok()?;
            menu.append(&listen).ok()?;
            menu.append(&item("settings", "Settings")).ok()?;
            menu.append(&PredefinedMenuItem::separator()).ok()?;
            menu.append(&item("close", "Close Vesper")).ok()?;
            let picture = super::icon();
            let icon = TrayIconBuilder::new()
                .with_tooltip("Vesper")
                .with_icon(Icon::from_rgba(picture.rgba, picture.width, picture.height).ok()?)
                .with_menu(Box::new(menu))
                .with_menu_on_left_click(false)
                .build()
                .ok()?;

            let menu_asker = asker.clone();
            MenuEvent::set_event_handler(Some(Arc::new(move |event: MenuEvent| {
                match event.id().as_ref() {
                    "show" => menu_asker.ask(Ask::Show),
                    "listen" => menu_asker.ask(Ask::Listen),
                    "settings" => menu_asker.ask(Ask::Settings),
                    "close" => menu_asker.ask(Ask::Close),
                    _ => {}
                }
            })));
            TrayIconEvent::set_event_handler(Some(move |event| {
                if let TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    ..
                } = event
                {
                    asker.ask(Ask::Switch);
                }
            }));
            Some(Self {
                listen,
                shown: Default::default(),
                _icon: icon,
            })
        }

        pub fn listening(&mut self, word: &str, on: bool) {
            // Clicking the item ticks it straight away, so check what it really shows.
            if self.shown.0 != word || self.listen.is_checked() != on {
                self.listen.set_text(format!("Listen for \"{word}\""));
                self.listen.set_checked(on);
                self.shown = (word.to_owned(), on);
            }
        }
    }

    /// A named signal. Whoever makes it first is the running Vesper, and anyone after
    /// that sets it off and stops.
    pub struct Only(HANDLE);

    impl Only {
        /// None if this same program is already running. That one is asked to show itself.
        pub fn new(program: &Path) -> Option<Self> {
            let path = program.to_string_lossy().to_lowercase().replace('\\', "/");
            let name = format!("Local\\Vesper {path}");
            let name: Vec<u16> = name.encode_utf16().take(250).chain([0]).collect();
            // SAFETY: plain Win32 calls. The name ends in a zero, and the handle is kept open.
            unsafe {
                let signal = CreateEventW(std::ptr::null(), 0, 0, name.as_ptr());
                if !signal.is_null() && GetLastError() == ERROR_ALREADY_EXISTS {
                    AllowSetForegroundWindow(ASFW_ANY);
                    SetEvent(signal);
                    return None;
                }
                Some(Self(signal))
            }
        }

        pub(super) fn show_when_opened_again(self, asker: Asker) {
            let signal = self.0 as usize; // a plain number can go to another thread
            std::thread::spawn(move || {
                // SAFETY: nothing closes this handle while the program runs.
                while unsafe { WaitForSingleObject(signal as HANDLE, INFINITE) } == WAIT_OBJECT_0 {
                    asker.ask(Ask::Show);
                }
            });
        }
    }
}

#[cfg(not(windows))]
pub struct Only;

#[cfg(not(windows))]
impl Only {
    pub fn new(_program: &std::path::Path) -> Option<Self> {
        Some(Self)
    }

    fn show_when_opened_again(self, asker: Asker) {
        let _ = asker;
    }
}
