"""Everything the assistant is able to do. If it isn't in this file, it can't happen.

The language model only *suggests* an action name and some arguments. Each one is
checked here before it runs. There is no action that deletes, sends, buys, runs a
command, or opens a path or web address chosen by the model.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

MAX_TIMER_SECONDS = 24 * 60 * 60
MAX_TIMERS = 20
MAX_NOTE_CHARS = 1000
MAX_RESULTS = 20
SEARCH_SECONDS = 10
SKIP_FOLDERS = {"node_modules", ".git", ".venv", "venv", "__pycache__", "appdata", "$recycle.bin"}


class ActionError(Exception):
    """A request that was refused or didn't work. The message is shown to the user."""


@dataclass
class Result:
    spoken: str  # short, read aloud
    detail: str = ""  # extra lines, printed only


# ---------- Windows-specific pieces ----------


def start_menu_apps() -> dict[str, str]:
    """Start menu name -> app ID, from Windows itself. The command is fixed text."""
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "ConvertTo-Json -Compress -InputObject @(Get-StartApps | Select-Object Name,AppID)"
    )
    done = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        timeout=20,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return {item["Name"]: item["AppID"] for item in json.loads(done.stdout.decode("utf-8-sig"))}


def launch_app_id(app_id: str) -> None:
    explorer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
    subprocess.Popen([str(explorer), "shell:AppsFolder\\" + app_id], close_fds=True)


def _windows_of(process: str) -> list[int]:
    """The normal, visible windows belonging to one program, such as Spotify.exe."""
    if sys.platform != "win32":
        raise ActionError("Closing and minimising only work on Windows.")
    from ctypes import wintypes as w

    user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    callback_type = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, w.LPARAM]
    user32.IsWindowVisible.argtypes = user32.GetWindowTextLengthW.argtypes = [w.HWND]
    user32.GetWindow.argtypes, user32.GetWindow.restype = [w.HWND, w.UINT], w.HWND
    user32.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    kernel32.OpenProcess.argtypes, kernel32.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    kernel32.CloseHandle.argtypes = [w.HANDLE]

    def program(window: int) -> str:
        pid = w.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x1000, False, pid.value)  # may only ask for its name
        if not handle:
            return ""
        try:
            path, size = ctypes.create_unicode_buffer(32768), w.DWORD(32768)
            found = kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size))
            return path.value.rpartition("\\")[2] if found else ""
        finally:
            kernel32.CloseHandle(handle)

    windows: list[int] = []

    def visit(window: int, _: int) -> bool:
        main_window = not user32.GetWindow(window, 4)  # 4 = its owner; pop-ups have one
        if main_window and user32.IsWindowVisible(window) and user32.GetWindowTextLengthW(window):
            if program(window).casefold() == process.casefold():
                windows.append(window)
        return True

    user32.EnumWindows(callback_type(visit), 0)
    return windows


def close_windows(process: str) -> int:
    """Same as clicking the X, so an app can still ask about unsaved work. Never forced."""
    return sum(_post(window, 0x0010, 0) for window in _windows_of(process))  # WM_CLOSE


def minimise_windows(process: str) -> int:
    return sum(_post(window, 0x0112, 0xF020) for window in _windows_of(process))  # WM_SYSCOMMAND, SC_MINIMIZE


def _post(window: int, message: int, value: int) -> bool:
    from ctypes import wintypes as w

    post = ctypes.WinDLL("user32").PostMessageW
    post.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    return bool(post(window, message, value, 0))


def press_play_pause() -> None:
    if sys.platform != "win32":
        raise ActionError("The play/pause key only works on Windows.")
    key = 0xB3  # VK_MEDIA_PLAY_PAUSE
    ctypes.windll.user32.keybd_event(key, 0, 0, 0)
    ctypes.windll.user32.keybd_event(key, 0, 2, 0)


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


class Actions:
    def __init__(
        self,
        settings: dict[str, Any],
        announce: Callable[[str], None],
        *,
        dry_run: bool = False,
        list_apps: Callable[[], dict[str, str]] = start_menu_apps,
        launch: Callable[[str], None] = launch_app_id,
        play_pause: Callable[[], None] = press_play_pause,
        close: Callable[[str], int] = close_windows,
        minimise: Callable[[str], int] = minimise_windows,
    ):
        self.apps = {k.strip().casefold(): v for k, v in settings["apps"].items()}
        self.programs = {k.strip().casefold(): v for k, v in settings["programs"].items()}
        self.search_folders = [Path(p).expanduser() for p in settings["search_folders"]]
        self.notes_file = Path(settings["notes_file"]).expanduser()
        self.announce = announce
        self.dry_run = dry_run
        self._list_apps, self._launch, self._play_pause = list_apps, launch, play_pause
        self._close, self._minimise = close, minimise
        self._installed: dict[str, str] | None = None
        self._timers: set[threading.Timer] = set()
        self._lock = threading.Lock()
        self.table: dict[str, Callable[[dict[str, Any]], Result]] = {
            "open_app": self.open_app,
            "close_app": self.close_app,
            "minimise_app": self.minimise_app,
            "play_pause_media": self.play_pause_media,
            "set_timer": self.set_timer,
            "find_files": self.find_files,
            "add_note": self.add_note,
        }

    def run(self, name: Any, args: Any) -> Result:
        action = self.table.get(name) if isinstance(name, str) else None
        if action is None:
            raise ActionError("That isn't something I'm able to do.")
        if not isinstance(args, dict):
            raise ActionError("I didn't get the details for that. Try saying it again.")
        return action(args)

    def _approved(self, args: dict[str, Any]) -> str:
        wanted = _one_line(args.get("app")).casefold()
        if wanted not in self.apps:
            raise ActionError(f"{wanted or 'That app'} isn't on your approved list.")
        return wanted

    def close_app(self, args: dict[str, Any]) -> Result:
        return self._window_action(args, self._close, "close", "Closing")

    def minimise_app(self, args: dict[str, Any]) -> Result:
        return self._window_action(args, self._minimise, "minimise", "Minimising")

    def _window_action(self, args: dict[str, Any], act: Callable[[str], int], verb: str, doing: str) -> Result:
        wanted = self._approved(args)
        name = self.apps[wanted]
        program = self.programs.get(wanted)
        if program is None:
            raise ActionError(f"I don't know which program {name} is. Add it under [programs] in settings.toml.")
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
                self._installed = self._list_apps()
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
                raise ActionError("I couldn't read your Start menu.") from exc
        by_name = {k.casefold(): v for k, v in self._installed.items()}
        app_id = by_name.get(menu_name.casefold())
        if app_id is None:
            self._installed = None  # look again next time, it may have just been installed
            raise ActionError(f"I can't find {menu_name} in your Start menu. Check its name in settings.toml.")
        try:
            self._launch(app_id)
        except OSError as exc:
            raise ActionError(f"Windows couldn't open {menu_name}.") from exc
        return Result(f"Opening {menu_name}.")

    def play_pause_media(self, args: dict[str, Any]) -> Result:
        if self.dry_run:
            return Result("Test mode: I would press play/pause.")
        self._play_pause()
        return Result("Pressed play/pause.")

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
                self._timers.discard(timer)
            self.announce(f"Your {length} timer{' for ' + label if label else ''} is done.")

        timer = threading.Timer(seconds, finished)
        timer.daemon = True
        with self._lock:
            if len(self._timers) >= MAX_TIMERS:
                raise ActionError(f"There are already {MAX_TIMERS} timers running.")
            self._timers.add(timer)
        timer.start()
        return Result(f"Timer set for {length}{', for ' + label if label else ''}.")

    def find_files(self, args: dict[str, Any]) -> Result:
        """Match file names only. File contents are never opened."""
        words = _one_line(args.get("words")).casefold().split()
        if not words:
            raise ActionError("Tell me part of the file's name.")
        if self.dry_run:
            return Result(f"Test mode: I would look for files named like {' '.join(words)}.")
        if not any(folder.is_dir() for folder in self.search_folders):
            raise ActionError("None of the search folders exist. Check search_folders in settings.toml.")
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

    def timers_running(self) -> int:
        with self._lock:
            return len(self._timers)


def tool_definitions(app_names: list[str]) -> list[dict[str, Any]]:
    """What the model is told it can ask for."""

    def tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
        parameters = {"type": "object", "properties": properties, "required": required}
        return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}

    number = {"type": "integer", "minimum": 0}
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
    ]
