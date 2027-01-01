"""Lets the desktop app run the assistant.

The app starts `assistant.py --app` and they swap one JSON object per line over
stdin and stdout, so there is no network port for anything else to connect to.

From the app:  {"do": "text", "text": "open spotify"}     a typed request
               {"do": "mic"}                              start listening, or stop and send
               {"do": "cancel"}                           stop listening or speaking, send nothing
               {"do": "set", "speak": true, "test_mode": false, "wake": true}
To the app:    {"event": "ready", "shortcut": "ctrl+shift+f9", "speak": false, "wake_word": "Vesper"}
               {"event": "state", "state": "loading" | "idle" | "listening" | "awake" | "thinking"}
               ("awake" is waiting for the request, after hearing just the trigger word)
               {"event": "level", "level": 0.4}           how loud you are, while listening or awake
               {"event": "wake", "on": true}              whether it is listening for the trigger word
               {"event": "you" | "reply" | "problem", "text": "...", "detail": "..."}
"""

from __future__ import annotations

import json
import queue
import re
import sys
import threading
import time
from difflib import SequenceMatcher
from typing import Any, Callable

import voice
from actions import Actions
from assistant import Assistant, Ollama, SetupError

NO_VOICE = "Voice isn't ready. To set it up, run: setup.ps1 -Voice"

LEVEL_SECONDS = 0.06  # how often the app is told how loud the microphone is
AWAKE_SECONDS = 8  # how long it waits for a request after hearing only the trigger word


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
    def __init__(self, settings: dict[str, Any], ollama: Ollama, send: Callable[..., None]):
        self.settings, self.ollama, self.send = settings, ollama, send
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
        self._level_sent = 0.0

    def start(self) -> None:
        app = self.settings["app"]
        self.send(event="ready", shortcut=app["shortcut"], speak=self.speak, wake_word=app["wake_word"])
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

    def _switch_microphone(self) -> None:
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

    # ---------- The trigger word ----------

    def _switch_wake_word(self) -> None:
        with self._lock:
            if self._wake_wanted and self.listener and self._wake_stop is None:
                self._wake_stop = threading.Event()
                threading.Thread(target=self._wait_for_wake_word, args=(self._wake_stop,), daemon=True).start()
            elif self._wake_stop and not self._wake_wanted:
                self._wake_stop.set()
                self._wake_stop, self._awake_until = None, 0.0
            elif self._wake_wanted and not self.listener and not self._loading:
                self._wake_wanted = False
                self.send(event="problem", text=NO_VOICE)
            on = self._wake_stop is not None
        if on or not self._wake_wanted:
            self.send(event="wake", on=on)
        self._show_state()

    def _ignore_sound(self) -> bool:
        # Its own voice, or a recording that was started another way.
        return self._recording is not None or bool(self.speaker and self.speaker.busy)

    def _wait_for_wake_word(self, stop: threading.Event) -> None:
        word = self.settings["app"]["wake_word"]
        try:
            for phrase in self.listener.phrases(lambda: not stop.is_set(), self._ignore_sound):
                if phrase is None:
                    if self._awake_until:
                        self._send_level()
                    if self._awake_until and time.monotonic() > self._awake_until and not self.listener.hearing:
                        self._awake_until = 0.0
                        self._show_state()
                    continue
                text = self.listener.transcribe(phrase, expect=word)
                request = after_wake_word(text, word)
                if stop.is_set() or self._recording:
                    continue
                if request is None and self._awake_until:
                    request = text
                if request is None:
                    continue  # not meant for us, so forget it
                threading.Thread(target=self.ollama.warm_up, daemon=True).start()
                if request:
                    self._awake_until = 0.0
                    self._add(lambda request=request: self._request(request))
                else:
                    self._awake_until = time.monotonic() + AWAKE_SECONDS
                    self._show_state()
                    beep(880)
        except Exception as exc:  # such as the microphone being unplugged
            with self._lock:
                if self._wake_stop is not stop:
                    return
                self._wake_stop, self._wake_wanted, self._awake_until = None, False, 0.0
            self.send(event="problem", text=f"I stopped listening for {word}: {exc}")
            self.send(event="wake", on=False)
            self._show_state()

    def _send_level(self) -> None:
        if time.monotonic() - self._level_sent >= LEVEL_SECONDS:
            self._level_sent = time.monotonic()
            self.send(event="level", level=self.listener.level)

    def _spoken_request(self, audio: Any) -> None:
        text = self.listener.transcribe(audio)
        if text:
            self._request(text)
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
            elif self._awake_until:
                state = "awake"
            elif self._waiting:
                state = "loading" if self._loading else "thinking"
            else:
                state = "idle"
            if state != self._last_state:
                self._last_state = state
                self.send(event="state", state=state)


def run(settings: dict[str, Any], ollama: Ollama) -> int:
    commands, output = sys.stdin, sys.stdout
    commands.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout = sys.stderr  # anything printed by a library must not mix with the messages
    lock = threading.Lock()

    def send(**event: Any) -> None:
        with lock:  # plain ASCII JSON, so the console's encoding doesn't matter
            print(json.dumps(event), file=output, flush=True)

    bridge = Bridge(settings, ollama, send)
    bridge.start()
    for line in commands:  # ends when the app closes
        try:
            bridge.command(json.loads(line))
        except ValueError:
            continue
    bridge.command({"do": "cancel"})
    bridge.finish()
    return 0
