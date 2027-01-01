//! Runs `assistant.py --app` in the background and swaps JSON lines with it.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{Receiver, channel};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Clone, Copy, Debug, Default, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum State {
    #[default]
    Loading,
    Idle,
    Listening,
    /// It heard just the trigger word and is waiting for the request.
    Awake,
    /// Typing what is said, until told to stop.
    Dictating,
    Thinking,
    /// The assistant isn't running. Only this app sets it.
    #[serde(skip)]
    Stopped,
}

#[derive(Debug, Deserialize, PartialEq)]
#[serde(tag = "event", rename_all = "lowercase")]
pub enum Event {
    Ready {
        shortcut: String,
        speak: bool,
        wake_word: String,
        missed_file: PathBuf,
    },
    /// How loud the microphone is, from 0 to 1.
    Level {
        level: f32,
    },
    /// Whether it is listening for the trigger word.
    Wake {
        on: bool,
    },
    State {
        state: State,
    },
    You {
        text: String,
    },
    Reply {
        text: String,
        #[serde(default)]
        detail: String,
    },
    Problem {
        text: String,
        #[serde(default)]
        detail: String,
    },
    /// It ended, with whatever it last said about why.
    #[serde(skip)]
    Ended {
        reason: String,
    },
}

/// Sends commands. Cheap to copy, so the shortcut can have one of its own.
#[derive(Clone)]
pub struct Sender(Arc<Mutex<Option<ChildStdin>>>);

impl Sender {
    fn send(&self, message: Value) {
        if let Some(pipe) = self.0.lock().unwrap().as_mut() {
            // If this fails the assistant has ended, and `Ended` reports that.
            let _ = writeln!(pipe, "{message}").and_then(|()| pipe.flush());
        }
    }

    pub fn text(&self, text: &str) {
        self.send(json!({"do": "text", "text": text}));
    }

    pub fn microphone(&self) {
        self.send(json!({"do": "mic"}));
    }

    pub fn cancel(&self) {
        self.send(json!({"do": "cancel"}));
    }

    pub fn speak(&self, on: bool) {
        self.send(json!({"do": "set", "speak": on}));
    }

    pub fn wake(&self, on: bool) {
        self.send(json!({"do": "set", "wake": on}));
    }

    pub fn test_mode(&self, on: bool) {
        self.send(json!({"do": "set", "test_mode": on}));
    }
}

pub struct Bridge {
    pub sender: Sender,
    pub events: Receiver<Event>,
    child: Child,
}

impl Bridge {
    /// `wake` is called whenever there is a new event to look at.
    pub fn start(folder: &Path, wake: impl Fn() + Send + 'static) -> Result<Self, String> {
        let python = python(folder).ok_or("Python isn't set up yet. Run setup.ps1 first.")?;
        let mut command = Command::new(python);
        command
            .arg(folder.join("assistant.py"))
            .arg("--app")
            .current_dir(folder)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }
        let mut child = command
            .spawn()
            .map_err(|error| format!("The assistant didn't start: {error}"))?;
        let input = child.stdin.take().expect("stdin is piped");
        let output = child.stdout.take().expect("stdout is piped");
        let errors = child.stderr.take().expect("stderr is piped");

        // Read stderr all the time, so that it can't fill up and block the assistant.
        let last_words = std::thread::spawn(move || {
            let mut last: Vec<String> = Vec::new();
            for line in lines(errors).filter(|line| !line.trim().is_empty()) {
                if last.len() == 3 {
                    last.remove(0);
                }
                last.push(line);
            }
            last.join("\n")
        });

        let (sender, events) = channel();
        std::thread::spawn(move || {
            for event in lines(output).filter_map(|line| parse(&line)) {
                if sender.send(event).is_err() {
                    return;
                }
                wake();
            }
            let reason = last_words.join().unwrap_or_default();
            if sender.send(Event::Ended { reason }).is_ok() {
                wake();
            }
        });

        Ok(Self {
            sender: Sender(Arc::new(Mutex::new(Some(input)))),
            events,
            child,
        })
    }
}

impl Drop for Bridge {
    /// Ask it to stop by closing its input, and only end it if it takes too long.
    fn drop(&mut self) {
        self.sender.cancel();
        self.sender.0.lock().unwrap().take();
        let deadline = Instant::now() + Duration::from_millis(1500);
        while Instant::now() < deadline {
            if matches!(self.child.try_wait(), Ok(Some(_))) {
                return;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn lines(pipe: impl std::io::Read) -> impl Iterator<Item = String> {
    BufReader::new(pipe)
        .split(b'\n')
        .map_while(Result::ok)
        .map(|line| String::from_utf8_lossy(&line).trim_end().to_owned())
}

fn parse(line: &str) -> Option<Event> {
    serde_json::from_str(line).ok()
}

fn python(folder: &Path) -> Option<PathBuf> {
    [".venv/Scripts/python.exe", ".venv/bin/python"]
        .iter()
        .map(|path| folder.join(path))
        .find(|path| path.is_file())
}

/// The folder with assistant.py in it: this program's own folder, or one above it.
pub fn find_folder(start: &Path) -> Option<PathBuf> {
    start
        .ancestors()
        .find(|folder| folder.join("assistant.py").is_file())
        .map(Path::to_path_buf)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn understands_every_event() {
        assert_eq!(
            parse(
                r#"{"event": "ready", "shortcut": "f9", "speak": true, "wake_word": "Vesper", "missed_file": "m.txt"}"#
            ),
            Some(Event::Ready {
                shortcut: "f9".into(),
                speak: true,
                wake_word: "Vesper".into(),
                missed_file: "m.txt".into()
            })
        );
        assert_eq!(
            parse(r#"{"event": "state", "state": "listening"}"#),
            Some(Event::State {
                state: State::Listening
            })
        );
        assert_eq!(
            parse(r#"{"event": "you", "text": "caf\u00e9"}"#),
            Some(Event::You { text: "café".into() })
        );
        assert_eq!(
            parse(r#"{"event": "reply", "text": "Found 1", "detail": "a.txt"}"#),
            Some(Event::Reply {
                text: "Found 1".into(),
                detail: "a.txt".into()
            })
        );
        assert_eq!(
            parse(r#"{"event": "problem", "text": "Oh no"}"#),
            Some(Event::Problem {
                text: "Oh no".into(),
                detail: String::new()
            })
        );
        for junk in [
            "",
            "hello",
            "{}",
            r#"{"event": "other"}"#,
            r#"{"event": "ended"}"#,
        ] {
            assert_eq!(parse(junk), None, "{junk}");
        }
    }

    #[test]
    fn finds_the_assistant_folder() {
        let here = Path::new(env!("CARGO_MANIFEST_DIR"));
        let found = find_folder(&here.join("target/release")).unwrap();
        assert_eq!(found, here.parent().unwrap());
        assert_eq!(find_folder(Path::new("/")), None);
    }
}
