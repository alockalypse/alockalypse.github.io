"""The choices made in the app's settings window.

settings.toml holds the defaults and is never changed. Choices are kept next to it in
my-settings.json, which Git ignores, so updating the assistant doesn't lose them.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

FILE_NAME = "my-settings.json"
VERBS = ("open", "close", "minimise")
# Closing "windows of" these would close every Store app, or the desktop's own folders.
SHARED_PROGRAMS = {"applicationframehost.exe", "explorer.exe"}


class Refused(Exception):
    """A choice that can't be saved. The message is shown in the window."""


def merge(settings: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """Lists of apps and so on are replaced whole, so that removing one works."""
    merged = {**settings, **changes}
    for part in ("app", "voice"):
        merged[part] = {**settings[part], **changes.get(part, {})}
    return merged


def read(path: Path) -> dict[str, Any]:
    """Raises OSError or ValueError if the file is damaged."""
    if not path.exists():
        return {}
    changes = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(changes, dict) or not all(isinstance(changes.get(p, {}), dict) for p in ("app", "voice")):
        raise ValueError("expected a JSON object")
    return changes


def write(path: Path, changes: dict[str, Any]) -> None:
    """Swap the file in one step, so that a crash can't leave half of one."""
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(changes, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(partial, path)


def for_window(settings: dict[str, Any]) -> dict[str, Any]:
    """The settings as the window shows them."""
    programs = {say.strip().casefold(): program for say, program in settings["programs"].items()}
    return {
        "apps": [
            {"say": say, "name": name, "program": programs.get(say.strip().casefold(), "")}
            for say, name in settings["apps"].items()
        ],
        "modes": [
            {"name": name, **{verb: mode.get(verb, []) for verb in VERBS}} for name, mode in settings["modes"].items()
        ],
        "shortcut": settings["app"]["shortcut"],
        "wake_word": settings["app"]["wake_word"],
        "voice": settings["voice"]["voice"],
        "speed": settings["voice"]["speed"],
        "search_folders": settings["search_folders"],
        "notes_file": settings["notes_file"],
    }


def from_window(shown: Any) -> dict[str, Any]:
    """Check what the window sent and turn it back into settings."""
    try:
        return _from_window(shown)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise Refused("I couldn't understand those settings.") from exc


def _from_window(shown: dict[str, Any]) -> dict[str, Any]:
    apps: dict[str, str] = {}
    programs: dict[str, str] = {}
    for app in shown["apps"]:
        say, name, program = _tidy(app["say"]).casefold(), _tidy(app["name"]), _tidy(app["program"])
        if not say or not name:
            raise Refused("Every app needs a name to say.")
        if say in apps:
            raise Refused(f'Two apps are both called "{say}". Change one of them.')
        apps[say] = name
        if program:
            if not re.fullmatch(r'[^\\/:*?"<>|]+\.exe', program, re.I) or program.casefold() in SHARED_PROGRAMS:
                raise Refused(f"{program} can't be used to close or minimise {name}.")
            programs[say] = program
    if not apps:
        raise Refused("Keep at least one app.")

    modes: dict[str, dict[str, list[str]]] = {}
    for mode in shown["modes"]:
        name = re.sub(r"\s*mode$", "", _tidy(mode["name"]).casefold())
        if not name:
            raise Refused("Every mode needs a name.")
        if name in modes:
            raise Refused(f'Two modes are both called "{name}". Change one of them.')
        modes[name] = {verb: [_tidy(app).casefold() for app in mode[verb]] for verb in VERBS if mode[verb]}
        if any(app not in apps for chosen in modes[name].values() for app in chosen):
            raise Refused(f"{name.capitalize()} mode uses an app that isn't in your list.")

    wake_word = shown["wake_word"].strip()
    if not wake_word.isalpha() or len(wake_word) < 3:
        raise Refused("The trigger word must be one word of at least 3 letters.")
    if not (shortcut := shown["shortcut"].strip()):
        raise Refused("Choose a shortcut.")
    if not re.fullmatch(r"[a-z]{2}_[a-z]+", shown["voice"]) or not 0.5 <= shown["speed"] <= 2:
        raise Refused("That voice or speed can't be used.")
    notes_file = shown["notes_file"].strip()
    if Path(notes_file).suffix.casefold() not in (".txt", ".md"):
        raise Refused("The notes file must end in .txt or .md.")
    return {
        "apps": apps,
        "programs": programs,
        "modes": modes,
        "search_folders": [folder.strip() for folder in shown["search_folders"] if folder.strip()],
        "notes_file": notes_file,
        "app": {"shortcut": shortcut, "wake_word": wake_word},
        "voice": {"voice": shown["voice"], "speed": shown["speed"]},
    }


def _tidy(text: str) -> str:
    """One line, with single spaces."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())
