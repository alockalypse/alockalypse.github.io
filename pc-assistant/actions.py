"""Everything the assistant is able to do. If it isn't in this file, it can't happen.

The language model only *suggests* an action name and some arguments. Each one is
checked here before it runs. There is no action that deletes, sends, buys, runs a
command, or opens a path or web address chosen by the model. windows.py does the work.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import windows
from windows import ActionError

MAX_TIMER_SECONDS = 24 * 60 * 60
MAX_TIMERS = 20
MAX_NOTE_CHARS = 1000
MAX_RESULTS = 20
SEARCH_SECONDS = 10
VOLUME_STEP = 10
TIMER_WORDS = {"timer", "timers", "the", "a", "my", "for"}
SKIP_FOLDERS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "appdata", "$recycle.bin"}

NOT_SUPPORTED = "not_supported"  # handled in assistant.py, which adds it to the list of missed requests


@dataclass
class Result:
    spoken: str  # short, read aloud
    detail: str = ""  # extra lines, printed only


# ---------- The actions ----------


def _whole_number(value: Any, name: str) -> int:
    if value in (None, ""):
        return 0
    if isinstance(value, bool):
        raise ActionError(f"The {name} didn't make sense.")
    try:
        number = float(value)
        if number != int(number):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ActionError(f"The {name} need to be a whole number.") from None
    if number < 0:
        raise ActionError("A timer can't be negative.")
    return int(number)


def _one_line(value: Any) -> str:
    text = "".join(c if c.isprintable() else " " for c in str(value or ""))
    return re.sub(r"\s+", " ", text).strip()


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def describe_duration(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [_plural(n, w) for n, w in ((hours, "hour"), (minutes, "minute"), (secs, "second")) if n]
    return " ".join(parts)


@dataclass(eq=False)
class Timer:
    label: str
    length: str
    ends: float
    clock: threading.Timer

    def name(self) -> str:
        return f"the {self.label or self.length} timer"

    def seconds_left(self) -> int:
        return max(1, round(self.ends - time.monotonic()))

    def matches(self, words: list[str]) -> bool:
        """Every word starts a word of its label or length. Numbers must match exactly."""
        mine = f"{self.label} {self.length}".casefold().replace("-", " ").split()
        return all(any(m == w or (not w.isdigit() and m.startswith(w)) for m in mine) for w in words)


class Actions:
    def __init__(
        self,
        settings: dict[str, Any],
        announce: Callable[[str], None],
        *,
        dry_run: bool = False,
        pc: Any = windows,
    ):
        self.use_settings(settings)
        self.announce = announce
        self.dry_run = dry_run
        self.pc = pc
        self._installed: dict[str, str] | None = None
        self._timers: list[Timer] = []
        self._lock = threading.Lock()
        self.table: dict[str, Callable[[dict[str, Any]], Result]] = {
            "open_app": self.open_app,
            "close_app": self.close_app,
            "minimise_app": self.minimise_app,
            "show_app": self.show_app,
            "start_mode": self.start_mode,
            "play_pause_media": self.play_pause_media,
            "skip_track": self.skip_track,
            "set_volume": self.set_volume,
            "set_timer": self.set_timer,
            "check_timers": self.check_timers,
            "cancel_timer": self.cancel_timer,
            "find_files": self.find_files,
            "add_note": self.add_note,
        }

    def use_settings(self, settings: dict[str, Any]) -> None:
        """Can be called again at any time. Timers carry on."""
        self.apps = {k.strip().casefold(): v for k, v in settings["apps"].items()}
        self.programs = {k.strip().casefold(): v for k, v in settings["programs"].items()}
        self.search_folders = [Path(p).expanduser() for p in settings["search_folders"]]
        self.notes_file = Path(settings["notes_file"]).expanduser()
        self.missed_file = Path(settings["missed_file"]).expanduser()
        self.modes = {k.strip().casefold(): v for k, v in settings["modes"].items()}

    def run(self, name: Any, args: Any) -> Result:
        action = self.table.get(name) if isinstance(name, str) else None
        if action is None:
            raise ActionError("That isn't something I'm able to do.")
        if not isinstance(args, dict):
            raise ActionError("I didn't get the details for that. Try saying it again.")
        return action(args)

    def show_app(self, args: dict[str, Any]) -> Result:
        wanted = self._approved(args)
        name, program = self.apps[wanted], self.programs.get(wanted)
        if self.dry_run:
            return Result(f"Test mode: I would bring {name} to the front.")
        if program and self.pc.show_window(program):
            return Result(f"Here's {name}.")
        return self.open_app(args)  # closed, or only in the tray

    def start_mode(self, args: dict[str, Any]) -> Result:
        """A set of apps to open, close and minimise, chosen by the user in the settings."""
        wanted = re.sub(r"\s*mode$", "", _one_line(args.get("mode")).casefold())
        if wanted not in self.modes:
            raise ActionError(f"There's no {wanted or 'such'} mode in your settings.")
        problems = []
        for verb, action in (("close", self.close_app), ("minimise", self.minimise_app), ("open", self.open_app)):
            for app in self.modes[wanted].get(verb, []):
                try:
                    action({"app": app})
                except ActionError as exc:
                    if verb == "open":  # an app that isn't open needs no closing
                        problems.append(str(exc))
        if problems:
            raise ActionError(f"{wanted.capitalize()} mode didn't fully work. " + " ".join(problems))
        if self.dry_run:
            return Result(f"Test mode: I would start {wanted} mode.")
        return Result(f"{wanted.capitalize()} mode is on.")

    def _approved(self, args: dict[str, Any]) -> str:
        wanted = _one_line(args.get("app")).casefold()
        if wanted not in self.apps:
            raise ActionError(f"{wanted or 'That app'} isn't on your approved list. You can add it in the settings.")
        return wanted

    def close_app(self, args: dict[str, Any]) -> Result:
        return self._window_action(args, self.pc.close_windows, "close", "Closing")

    def minimise_app(self, args: dict[str, Any]) -> Result:
        return self._window_action(args, self.pc.minimise_windows, "minimise", "Minimising")

    def _window_action(self, args: dict[str, Any], act: Callable[[str], int], verb: str, doing: str) -> Result:
        wanted = self._approved(args)
        name = self.apps[wanted]
        program = self.programs.get(wanted)
        if program is None:
            raise ActionError(f"I don't know which program {name} is. Choose it in the settings, under Apps.")
        if self.dry_run:
            return Result(f"Test mode: I would {verb} {name}.")
        if not act(program):
            raise ActionError(f"I can't find an open {name} window that I can {verb}.")
        return Result(f"{doing} {name}.")

    def open_app(self, args: dict[str, Any]) -> Result:
        wanted = self._approved(args)
        menu_name = self.apps[wanted]
        if self.dry_run:
            return Result(f"Test mode: I would open {menu_name}.")
        if self._installed is None:
            try:
                self._installed = self.pc.start_menu_apps()
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
                raise ActionError("I couldn't read your Start menu.") from exc
        by_name = {k.casefold(): v for k, v in self._installed.items()}
        app_id = by_name.get(menu_name.casefold())
        if app_id is None:
            self._installed = None  # look again next time, it may have just been installed
            raise ActionError(f"I can't find {menu_name} in your Start menu. Check it in the settings, under Apps.")
        try:
            self.pc.launch_app_id(app_id)
        except OSError as exc:
            raise ActionError(f"Windows couldn't open {menu_name}.") from exc
        return Result(f"Opening {menu_name}.")

    def play_pause_media(self, args: dict[str, Any]) -> Result:
        if self.dry_run:
            return Result("Test mode: I would press play/pause.")
        self.pc.press_media_key(windows.PLAY_PAUSE)
        return Result("Pressed play/pause.")

    def skip_track(self, args: dict[str, Any]) -> Result:
        direction = _one_line(args.get("direction")).casefold()
        if direction not in ("next", "previous"):
            raise ActionError("I can skip to the next or the previous track.")
        if self.dry_run:
            return Result(f"Test mode: I would skip to the {direction} track.")
        self.pc.press_media_key(windows.NEXT_TRACK if direction == "next" else windows.PREVIOUS_TRACK)
        return Result(f"{direction.capitalize()} track.")

    def set_volume(self, args: dict[str, Any]) -> Result:
        change = _one_line(args.get("change")).casefold()
        level = None
        if args.get("level") not in (None, ""):
            level = _whole_number(args["level"], "volume")
            if level > 100:
                raise ActionError("The volume goes from 0 to 100.")
        elif change not in ("up", "down", "mute", "unmute"):
            raise ActionError("Tell me a volume from 0 to 100, or up, down, mute or unmute.")
        if level is not None:
            doing, options = f"set the volume to {level}", {"level": level, "mute": False if level else None}
        elif change in ("up", "down"):
            step = VOLUME_STEP if change == "up" else -VOLUME_STEP
            doing, options = f"turn the volume {change}", {"change": step}
        else:
            doing, options = f"{change} the sound", {"mute": change == "mute"}
        if self.dry_run:
            return Result(f"Test mode: I would {doing}.")
        now = self.pc.set_volume(**options)
        return Result({"mute": "Muted.", "unmute": "Unmuted."}.get(change if level is None else "", f"Volume {now}."))

    def set_timer(self, args: dict[str, Any]) -> Result:
        seconds = (
            _whole_number(args.get("hours"), "hours") * 3600
            + _whole_number(args.get("minutes"), "minutes") * 60
            + _whole_number(args.get("seconds"), "seconds")
        )
        if not 1 <= seconds <= MAX_TIMER_SECONDS:
            raise ActionError("Timers can be from 1 second to 24 hours.")
        label = _one_line(args.get("label"))[:60]
        length = describe_duration(seconds)
        if self.dry_run:
            return Result(f"Test mode: I would set a timer for {length}.")

        def finished() -> None:
            with self._lock:
                if timer not in self._timers:
                    return  # cancelled at the last moment
                self._timers.remove(timer)
            self.announce(f"Your {length} timer{' for ' + label if label else ''} is done.")

        clock = threading.Timer(seconds, finished)
        clock.daemon = True
        timer = Timer(label, length, time.monotonic() + seconds, clock)
        with self._lock:
            if len(self._timers) >= MAX_TIMERS:
                raise ActionError(f"There are already {MAX_TIMERS} timers running.")
            self._timers.append(timer)
        clock.start()
        return Result(f"Timer set for {length}{', for ' + label if label else ''}.")

    def check_timers(self, args: dict[str, Any]) -> Result:
        with self._lock:
            timers = sorted(self._timers, key=lambda timer: timer.ends)
        if not timers:
            return Result("There are no timers running.")
        left = [f"{describe_duration(timer.seconds_left())} left on {timer.name()}" for timer in timers]
        return Result(". ".join(left) + ".")

    def cancel_timer(self, args: dict[str, Any]) -> Result:
        which = [w for w in _one_line(args.get("which")).casefold().replace("-", " ").split() if w not in TIMER_WORDS]
        with self._lock:
            if not self._timers:
                raise ActionError("There are no timers running.")
            chosen = [timer for timer in self._timers if which == ["all"] or timer.matches(which)]
            if not chosen:
                raise ActionError(f"I can't find a timer for {' '.join(which)}.")
            if len(chosen) > 1 and which != ["all"]:
                names = ", ".join(timer.name() for timer in chosen)
                raise ActionError(f"Which one? There's {names}.")
            if not self.dry_run:
                for timer in chosen:
                    timer.clock.cancel()
                    self._timers.remove(timer)
        names = "all timers" if which == ["all"] else chosen[0].name()
        return Result(f"Test mode: I would cancel {names}." if self.dry_run else f"Cancelled {names}.")

    def find_files(self, args: dict[str, Any]) -> Result:
        """Match file names only. File contents are never opened."""
        words = _one_line(args.get("words")).casefold().split()
        if not words:
            raise ActionError("Tell me part of the file's name.")
        if self.dry_run:
            return Result(f"Test mode: I would look for files named like {' '.join(words)}.")
        if not any(folder.is_dir() for folder in self.search_folders):
            raise ActionError("None of the search folders exist. Choose some in the settings, under Files.")
        found: set[Path] = set()
        deadline, out_of_time = time.monotonic() + SEARCH_SECONDS, False
        for folder in self.search_folders:
            for where, subfolders, files in os.walk(folder):
                subfolders[:] = [d for d in subfolders if d.casefold() not in SKIP_FOLDERS]
                found.update(Path(where, f) for f in files if all(w in f.casefold() for w in words))
                if time.monotonic() > deadline:
                    out_of_time = True
                    break
            if out_of_time:
                break
        note = " I ran out of time, so there may be more." if out_of_time else ""
        if not found:
            return Result(f"I found no files with {' '.join(words)} in the name.{note}")

        def newest(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        ordered = sorted(found, key=newest, reverse=True)
        lines = [str(p) for p in ordered[:MAX_RESULTS]]
        if len(ordered) > MAX_RESULTS:
            lines.append(f"...and {len(ordered) - MAX_RESULTS} more")
        return Result(f"I found {_plural(len(ordered), 'file')}. Newest: {ordered[0].stem}.{note}", "\n".join(lines))

    def add_note(self, args: dict[str, Any]) -> Result:
        text = _one_line(args.get("text"))
        if not text:
            raise ActionError("The note was empty.")
        if len(text) > MAX_NOTE_CHARS:
            raise ActionError(f"Notes can be up to {MAX_NOTE_CHARS} characters.")
        if self.dry_run:
            return Result(f"Test mode: I would note: {text}")
        try:
            self.notes_file.parent.mkdir(parents=True, exist_ok=True)
            with self.notes_file.open("a", encoding="utf-8") as fh:  # "a" can only add to the end
                fh.write(f"- {datetime.now():%Y-%m-%d %H:%M} {text}\n")
        except OSError as exc:
            raise ActionError("I couldn't write to your notes file.") from exc
        return Result("Noted.", text)

    def type_text(self, text: str) -> Result:
        """For dictation. The model can't ask for this: it only ever gets the user's own words."""
        text = _one_line(text)
        if self.dry_run:
            return Result(f"Test mode: I would type: {text}")
        self.pc.type_text(text + " ")
        return Result("Typed.", text)

    def timers_running(self) -> int:
        with self._lock:
            return len(self._timers)


def tool_definitions(app_names: list[str], modes: list[str]) -> list[dict[str, Any]]:
    """What the model is told it can ask for."""

    def tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
        parameters = {"type": "object", "properties": properties, "required": required}
        return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}

    number = {"type": "integer", "minimum": 0}
    mode = {"mode": {"type": "string", "enum": modes}}
    return [
        tool(
            "open_app",
            "Open one of the approved apps.",
            {"app": {"type": "string", "enum": app_names}},
            ["app"],
        ),
        tool(
            "close_app",
            "Close all windows of one of the approved apps.",
            {"app": {"type": "string", "enum": app_names}},
            ["app"],
        ),
        tool(
            "minimise_app",
            "Minimise (hide) all windows of one of the approved apps.",
            {"app": {"type": "string", "enum": app_names}},
            ["app"],
        ),
        tool(
            "show_app",
            "Switch to one of the approved apps: bring its window to the front.",
            {"app": {"type": "string", "enum": app_names}},
            ["app"],
        ),
        *([tool("start_mode", "Start one of the user's modes, such as gaming mode.", mode, ["mode"])] if modes else []),
        tool(
            "skip_track",
            "Skip to the next or previous song.",
            {"direction": {"type": "string", "enum": ["next", "previous"]}},
            ["direction"],
        ),
        tool(
            "set_volume",
            "Change the PC's volume. Give either level or change.",
            {
                "level": {"type": "integer", "minimum": 0, "maximum": 100},
                "change": {"type": "string", "enum": ["up", "down", "mute", "unmute"]},
            },
            [],
        ),
        tool("play_pause_media", "Press the play/pause key: plays, pauses or resumes whatever is playing.", {}, []),
        tool(
            "set_timer",
            "Start a countdown timer.",
            {
                "hours": number,
                "minutes": number,
                "seconds": number,
                "label": {"type": "string", "description": "What it is for, only if the user said"},
            },
            [],
        ),
        tool("check_timers", "Say how long is left on the timers.", {}, []),
        tool(
            "cancel_timer",
            "Cancel a timer.",
            {"which": {"type": "string", "description": "Its label or length, or all. Empty if the user didn't say"}},
            [],
        ),
        tool(
            "find_files",
            "Find files on this PC by name.",
            {"words": {"type": "string", "description": "Words from the file name only"}},
            ["words"],
        ),
        tool(
            "add_note",
            "Add a line to the user's notes file.",
            {"text": {"type": "string", "description": "The note, in the user's words"}},
            ["text"],
        ),
        tool(
            NOT_SUPPORTED,
            "Use this when the user asks you to do something that no other tool can do.",
            {"request": {"type": "string", "description": "What they wanted, in a few words"}},
            ["request"],
        ),
    ]
