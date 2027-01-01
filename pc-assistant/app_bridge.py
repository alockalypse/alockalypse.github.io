"""Lets the desktop app run the assistant.

The app starts `assistant.py --app` and they swap one JSON object per line over
stdin and stdout, so there is no network port for anything else to connect to.

From the app:  {"do": "text", "text": "open spotify"}     a typed request
               {"do": "mic"}                              start listening, or stop and send
               {"do": "cancel"}                           stop listening or speaking, send nothing
               {"do": "set", "speak": true, "test_mode": false, "wake": true}
               {"do": "save", "settings": {...}}          choices from the settings window
               {"do": "list_apps"}                        for choosing one in the settings window
               {"do": "try_voice"}                        say something in the chosen voice
To the app:    {"event": "ready", "settings": {...}, "speak": false, "missed_file": "C:\\\\..."}
                                                          user_settings.py has what is in the settings
               {"event": "saved", "settings": {...}}      they are in use now
               {"event": "refused", "text": "..."}        nothing was saved, and why
               {"event": "apps", "installed": [{"name": "Spotify", "program": "Spotify.exe"}]}
               {"event": "apps", "open": ["Spotify.exe"]}  programs with a window open
               {"event": "state", "state": "loading" | "idle" | "listening" | "awake" | "dictating" | "thinking"}
               ("awake" is waiting for the request, after hearing just the trigger word)
               {"event": "level", "level": 0.4}           how loud you are, while listening or awake
               {"event": "wake", "on": true}              whether it is listening for the trigger word
               {"event": "you" | "reply" | "problem", "text": "...", "detail": "..."}
"""

from __future__ import annotations

import json
import queue
import re
import subprocess
import sys
import threading
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

import user_settings
import voice
from actions import ActionError, Actions
from assistant import Assistant, Ollama, SetupError, check_settings

NO_VOICE = "Voice isn't ready. To set it up, run: setup.ps1 -Voice"

LEVEL_SECONDS = 0.06  # how often the app is told how loud the microphone is
AWAKE_SECONDS = 8  # how long it waits for a request after hearing only the trigger word
DICTATION_SECONDS = 30  # dictation ends after this long without speech

# "type see you at eight", or just "dictate" to keep going until told to stop.
DICTATE = re.compile(r"\W*(?:please\W+)?(?:type|dictate|(?:start|take) (?:dictating|dictation|typing))\b\W*(.*)", re.I | re.S)
STOP_DICTATING = re.compile(r"(.*?)\W*\b(?:stop|end|finish) (?:dictating|dictation|typing)\W*", re.I | re.S)


def after_wake_word(text: str, word: str) -> str | None:
    """What was said after the trigger word, or None if it didn't come first.

    Close spellings with the same first letter count, because Whisper may write Vesper
    as Vespa, for example. Jasper and whisper don't.
    """
    found = re.match(r"\W*(?:(?:hey|hi|ok|okay)\W+)?(\w+)(?:'s)?\W*(.*)", text, re.IGNORECASE | re.DOTALL)
    if not found:
        return None
    heard, word = found[1].casefold(), word.casefold()
    if heard[0] != word[0] or SequenceMatcher(None, heard, word).ratio() < 0.72:
        return None
    return found[2].strip()


def beep(pitch: int) -> None:
    """Shows that listening started or stopped, even when the window is out of sight."""
    if sys.platform == "win32":
        import winsound

        winsound.Beep(pitch, 80)


class Bridge:
    def __init__(self, settings: dict[str, Any], ollama: Ollama, send: Callable[..., None], changes_file: Path):
        self.settings, self.ollama, self.send = settings, ollama, send
        self.changes_file = changes_file
        self.actions = Actions(settings, self.say)
        self.assistant = Assistant(ollama, self.actions, self.say)
        self.listener: Any = None
        self.speaker: Any = None
        self.speak = settings["voice"]["spoken_replies"]
        self._jobs: queue.Queue[Callable[[], None]] = queue.Queue()
        self._lock = threading.RLock()
        self._waiting = 0
        self._loading = True
        self._recording: threading.Event | None = None  # set it to stop the current recording
        self._cancelled = False
        self._last_state = ""
        self._wake_stop: threading.Event | None = None  # set it to stop listening for the trigger word
        self._wake_wanted = False
        self._awake_until = 0.0
        self._dictating_until = 0.0
        self._dictating_into = 0  # the window that dictation started in
        self._level_sent = 0.0

    def start(self) -> None:
        self.send(
            event="ready",
            settings=user_settings.for_window(self.settings),
            speak=self.speak,
            missed_file=str(self.actions.missed_file),
        )
        self._add(self._load)
        threading.Thread(target=self._work, daemon=True).start()

    def finish(self) -> None:
        """Wait for what was already asked for."""
        self._jobs.join()

    # ---------- Commands from the app ----------

    def command(self, message: Any) -> None:
        if not isinstance(message, dict):
            return
        match message.get("do"):
            case "text":
                text = message.get("text")
                if isinstance(text, str) and text.strip():
                    self._hush()
                    self._add(lambda: self._request(text.strip()))
            case "mic":
                self._switch_microphone()
            case "cancel":
                self._hush()
                self._stop_dictating()
                with self._lock:
                    self._awake_until = 0.0
                    if self._recording:
                        self._cancelled = True
                        self._recording.set()
                self._show_state()
            case "set":
                if isinstance(message.get("test_mode"), bool):
                    self.actions.dry_run = message["test_mode"]
                if isinstance(message.get("speak"), bool):
                    self.speak = message["speak"]
                    if not self.speak:
                        self._hush()
                    elif self.speaker is None:
                        self._add(self._load_speaker)
                if isinstance(message.get("wake"), bool):
                    self._wake_wanted = message["wake"]
                    self._switch_wake_word()

            case "save":
                self._save(message.get("settings"))
            case "list_apps":
                threading.Thread(target=self._list_apps, daemon=True).start()
            case "try_voice":
                self._hush()
                self._add(self._try_voice)

    # ---------- The settings window ----------

    def _save(self, shown: Any) -> None:
        try:
            changes = user_settings.from_window(shown)
            settings = user_settings.merge(self.settings, changes)
            check_settings(settings, "Settings")
            user_settings.write(self.changes_file, changes)
        except (user_settings.Refused, SetupError) as exc:
            self.send(event="refused", text=str(exc))
            return
        except OSError as exc:
            self.send(event="refused", text=f"I couldn't save that: {exc.strerror}")
            return
        self.settings = settings
        self.actions.use_settings(settings)
        self.assistant.settings_changed()
        if self.speaker:
            self.speaker.voice, self.speaker.speed = settings["voice"]["voice"], settings["voice"]["speed"]
        self.send(event="saved", settings=user_settings.for_window(settings))

    def _list_apps(self) -> None:
        try:
            programs = self.actions.pc.open_programs()
            programs = [program for program in programs if program.casefold() not in user_settings.SHARED_PROGRAMS]
            self.send(event="apps", open=programs)  # first, because the Start menu takes a few seconds
            self.send(event="apps", installed=self.actions.pc.installed_apps())
        except (ActionError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            self.send(event="refused", text="I couldn't read your Start menu.")

    def _try_voice(self) -> None:
        self._load_speaker()
        if self.speaker:
            self.speaker.say("Hello. This is how I sound.")

    def _switch_microphone(self) -> None:
        if self._stop_dictating():
            return
        with self._lock:
            if self._recording:
                self._recording.set()
                return
            if self.listener is None:
                self.send(event="problem", text="The microphone isn't ready yet.")
                return
            self._recording, self._cancelled, self._awake_until = threading.Event(), False, 0.0
            stop = self._recording
        self._hush()
        self._show_state()
        threading.Thread(target=self.ollama.warm_up, daemon=True).start()
        threading.Thread(target=self._record, args=(stop,), daemon=True).start()

    # ---------- Work that takes time ----------

    def _add(self, job: Callable[[], None]) -> None:
        with self._lock:
            self._waiting += 1
        self._jobs.put(job)
        self._show_state()

    def _work(self) -> None:
        while True:
            job = self._jobs.get()
            try:
                job()
            except Exception as exc:  # one fault must not stop the assistant
                self.send(event="problem", text=f"Something went wrong: {exc}")
            finally:
                with self._lock:
                    self._waiting -= 1
                self._show_state()
                self._jobs.task_done()

    def _load(self) -> None:
        try:
            self.ollama.check()
        except SetupError as exc:
            self.send(event="problem", text=str(exc))
        try:
            self.listener = voice.Listener(self.settings["voice"]["whisper_model"])
        except Exception as exc:
            self.send(event="problem", text=NO_VOICE, detail=str(exc))
        self._switch_wake_word()
        if self.speak:
            self._load_speaker()
        self.ollama.warm_up()
        self._loading = False

    def _load_speaker(self) -> None:
        if self.speaker is None:
            try:
                self.speaker = voice.Speaker(self.settings["voice"]["voice"], self.settings["voice"]["speed"])
            except Exception as exc:
                self.send(event="problem", text=NO_VOICE, detail=str(exc))

    def _record(self, stop: threading.Event) -> None:
        audio = None
        try:
            beep(880)
            audio = self.listener.record_while(lambda: self._send_level() or not stop.is_set())
        except Exception as exc:  # such as no microphone being plugged in
            self.send(event="problem", text=f"The microphone didn't work: {exc}")
        with self._lock:
            self._recording = None
            if audio is not None and not self._cancelled:
                self._add(lambda: self._spoken_request(audio))
        self._show_state()
        beep(440)

    # ---------- The trigger word and dictation ----------

    def _switch_wake_word(self) -> None:
        if self._wake_wanted and not self.listener and not self._loading:
            self._wake_wanted = False
            self.send(event="problem", text=NO_VOICE)
        self._open_or_close_microphone()
        if self.listener or not self._wake_wanted:
            self.send(event="wake", on=self._wake_wanted)
        self._show_state()

    def _open_or_close_microphone(self) -> None:
        """Keep the microphone open for as long as the trigger word or dictation needs it."""
        with self._lock:
            needed = self._wake_wanted or bool(self._dictating_until)
            if needed and self.listener and self._wake_stop is None:
                self._wake_stop = threading.Event()
                threading.Thread(target=self._hear_phrases, args=(self._wake_stop,), daemon=True).start()
            elif self._wake_stop and not needed:
                self._wake_stop.set()
                self._wake_stop = None
            if not self._wake_wanted:
                self._awake_until = 0.0

    def _ignore_sound(self) -> bool:
        # Its own voice, or a recording that was started another way.
        return self._recording is not None or bool(self.speaker and self.speaker.busy)

    def _hear_phrases(self, stop: threading.Event) -> None:
        try:
            for phrase in self.listener.phrases(lambda: not stop.is_set(), self._ignore_sound):
                if phrase is None:
                    self._between_phrases()
                elif self._dictating_until:
                    text = self.listener.transcribe(phrase)
                    if self._dictating_until and not stop.is_set():
                        self._dictate(text)
                elif self._wake_wanted:
                    self._listen_for_wake_word(phrase, stop)
        except Exception as exc:  # such as the microphone being unplugged
            with self._lock:
                if self._wake_stop is not stop:
                    return
                self._wake_stop, self._wake_wanted = None, False
                self._awake_until = self._dictating_until = 0.0
            self.send(event="problem", text=f"The microphone stopped working: {exc}")
            self.send(event="wake", on=False)
            self._show_state()

    def _between_phrases(self) -> None:
        if self._awake_until or self._dictating_until:
            self._send_level()
        if self.listener.hearing:
            return
        now = time.monotonic()
        if self._awake_until and now > self._awake_until:
            self._awake_until = 0.0
            self._show_state()
        if self._dictating_until and now > self._dictating_until:
            self._stop_dictating()

    def _listen_for_wake_word(self, phrase: Any, stop: threading.Event) -> None:
        word = self.settings["app"]["wake_word"]
        text = self.listener.transcribe(phrase, expect=word)
        request = after_wake_word(text, word)
        if stop.is_set() or self._recording:
            return
        if request is None and self._awake_until:
            request = text
        if request is None:
            return  # not meant for us, so forget it
        threading.Thread(target=self.ollama.warm_up, daemon=True).start()
        if request:
            self._awake_until = 0.0
            self._add(lambda: self._spoken(request))
        else:
            self._awake_until = time.monotonic() + AWAKE_SECONDS
            self._show_state()
            beep(880)

    def _spoken(self, text: str) -> None:
        """A spoken request. Dictation is handled here, so the model never rewords it."""
        found = DICTATE.fullmatch(text)
        if not found:
            self._request(text)
            return
        self.send(event="you", text=text)
        if words := found[1].strip():
            self._type(words)
        else:
            self._start_dictating()

    def _type(self, text: str) -> bool:
        try:
            result = self.actions.type_text(text)
        except ActionError as exc:
            self.send(event="problem", text=str(exc), detail=text)
            return False
        self.send(event="reply", text=result.spoken, detail=result.detail)
        return True

    def _start_dictating(self) -> None:
        if not self.actions.dry_run:
            self._dictating_into = self.actions.pc.front_window()
        self._dictating_until = time.monotonic() + DICTATION_SECONDS
        self.listener.keep_long_phrases = True
        self._open_or_close_microphone()
        self._show_state()
        beep(880)

    def _stop_dictating(self) -> bool:
        if not self._dictating_until:
            return False
        self._dictating_until = 0.0
        self.listener.keep_long_phrases = False
        self._open_or_close_microphone()
        self._show_state()
        beep(440)
        return True

    def _dictate(self, text: str) -> None:
        stopping = STOP_DICTATING.fullmatch(text)
        words = (stopping[1] if stopping else text).strip()
        if words:
            if not self.actions.dry_run and self.actions.pc.front_window() != self._dictating_into:
                self.send(event="problem", text="You changed window, so I stopped typing.", detail=words)
                self._stop_dictating()
                return
            if not self._type(words):
                stopping = True
        if stopping:
            self._stop_dictating()
        else:
            self._dictating_until = time.monotonic() + DICTATION_SECONDS

    def _send_level(self) -> None:
        if time.monotonic() - self._level_sent >= LEVEL_SECONDS:
            self._level_sent = time.monotonic()
            self.send(event="level", level=self.listener.level)

    def _spoken_request(self, audio: Any) -> None:
        text = self.listener.transcribe(audio)
        if text:
            self._spoken(text)
        else:
            self.send(event="problem", text="I didn't hear anything.")

    def _request(self, text: str) -> None:
        self.send(event="you", text=text)
        self.assistant.handle(text)

    # ---------- Telling the app ----------

    def say(self, spoken: str, detail: str = "") -> None:
        self.send(event="reply", text=spoken, detail=detail)
        if self.speak and self.speaker:
            self.speaker.say(spoken)

    def _hush(self) -> None:
        if self.speaker:
            self.speaker.stop()

    def _show_state(self) -> None:
        with self._lock:
            if self._recording:
                state = "listening"
            elif self._dictating_until:
                state = "dictating"
            elif self._awake_until:
                state = "awake"
            elif self._waiting:
                state = "loading" if self._loading else "thinking"
            else:
                state = "idle"
            if state != self._last_state:
                self._last_state = state
                self.send(event="state", state=state)


def run(settings: dict[str, Any], ollama: Ollama, changes_file: Path, problem: str) -> int:
    commands, output = sys.stdin, sys.stdout
    commands.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout = sys.stderr  # anything printed by a library must not mix with the messages
    lock = threading.Lock()

    def send(**event: Any) -> None:
        with lock:  # plain ASCII JSON, so the console's encoding doesn't matter
            print(json.dumps(event), file=output, flush=True)

    bridge = Bridge(settings, ollama, send, changes_file)
    bridge.start()
    if problem:
        send(event="problem", text=problem)
    for line in commands:  # ends when the app closes
        try:
            bridge.command(json.loads(line))
        except ValueError:
            continue
    bridge.command({"do": "cancel"})
    bridge.finish()
    return 0
