"""A small assistant for a Windows PC. It runs locally and can do a short list of things.

    python assistant.py              type requests
    python assistant.py --dry-run    say what would happen, without doing it
    python assistant.py --talk       hold a key and speak instead of typing
    python assistant.py --speak      read replies aloud
    python assistant.py --app        used by the desktop app, see app_bridge.py
    python assistant.py --check      check that Ollama and the approved apps are ready

The model only picks an action. actions.py decides whether it is allowed, and the
reply about what happened comes from there too, so the model can't misreport it.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import user_settings
from actions import NOT_SUPPORTED, ActionError, Actions, tool_definitions
from windows import start_menu_apps

HERE = Path(__file__).resolve().parent
MAX_ACTIONS_PER_REQUEST = 3
REMEMBERED_REQUESTS = 6
MODEL_OPTIONS = {"temperature": 0, "num_ctx": 8192}
MODEL_TIMEOUT = 180  # the first request also loads the model

SYSTEM_PROMPT = """You are Vesper, a voice assistant on the user's Windows PC. Use a tool whenever the \
user asks for something a tool can do, and only when they ask for it. Call each tool once per \
thing asked. Never say that you have done something unless you called a tool for it. If they ask \
for something to be done and no other tool can do it, call not_supported. If they only ask a \
question, answer it in one or two plain sentences without formatting. If a needed detail is \
missing, ask for it."""

# A reply like this, without an action, also counts as a missed request.
CANT = re.compile(r"\b(can't|cannot|can not|unable to|not able to|don't have (a|the|any) (tool|way|ability))\b", re.I)
MAX_MISSED_BYTES = 1_000_000


class SetupError(Exception):
    """Something needs fixing before the assistant can run. Shown to the user."""


# ---------- Settings ----------

SETTING_TYPES: dict[str, Any] = {
    "model": str,
    "ollama_url": str,
    "search_folders": list,
    "notes_file": str,
    "missed_file": str,
    "apps": dict,
    "programs": dict,
    "modes": dict,
    "voice": dict,
    "app": dict,
}
VOICE_TYPES: dict[str, Any] = {
    "push_to_talk": bool,
    "spoken_replies": bool,
    "talk_key": str,
    "whisper_model": str,
    "voice": str,
    "speed": (int, float),
}


def _check_types(found: dict[str, Any], expected: dict[str, Any], where: str) -> None:
    if missing := expected.keys() - found.keys():
        raise SetupError(f"{where} is missing: {', '.join(sorted(missing))}")
    if unknown := found.keys() - expected.keys():
        raise SetupError(f"{where} has settings I don't know: {', '.join(sorted(unknown))}")
    for name, kind in expected.items():
        value = found[name]
        if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
            raise SetupError(f"{where}: {name} has the wrong kind of value")


def load_changes(settings: dict[str, Any], path: Path) -> tuple[dict[str, Any], str]:
    """Add the choices made in the settings window. If that file is damaged, use the
    defaults and say so, because the window is the only easy place to put it right."""
    try:
        merged = user_settings.merge(settings, user_settings.read(path))
        check_settings(merged, path.name)
        return merged, ""
    except (OSError, ValueError, TypeError, AttributeError, SetupError) as exc:
        return settings, f"I couldn't read your saved settings, so I'm using the defaults. ({exc})"


def load_settings(path: Path) -> dict[str, Any]:
    try:
        settings = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise SetupError(f"I couldn't read {path}: {exc.strerror}") from exc
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise SetupError(f"{path.name} has a mistake in it: {exc}\nPut Windows paths in 'single quotes'.") from exc
    check_settings(settings, path.name)
    return settings


def check_settings(settings: dict[str, Any], file: str) -> None:
    _check_types(settings, SETTING_TYPES, file)
    _check_types(settings["voice"], VOICE_TYPES, f"{file} [voice]")
    _check_types(settings["app"], {"shortcut": str, "wake_word": str}, f"{file} [app]")
    if not settings["app"]["wake_word"].isalpha():
        raise SetupError(f"{file}: wake_word must be one word, with letters only")
    if not all(isinstance(p, str) for p in settings["search_folders"]):
        raise SetupError(f"{file}: search_folders must be a list of paths in quotes")
    if not settings["apps"] or not all(isinstance(v, str) for v in settings["apps"].values()):
        raise SetupError(f'{file}: each line under [apps] should look like: spotify = "Spotify"')
    if not all(isinstance(v, str) for v in settings["programs"].values()):
        raise SetupError(f'{file}: each line under [programs] should look like: spotify = "Spotify.exe"')
    approved = {name.strip().casefold() for name in settings["apps"]}
    for name, mode in settings["modes"].items():
        if not isinstance(mode, dict) or mode.keys() - {"open", "close", "minimise"}:
            raise SetupError(f"{file}: [modes.{name}] can have open, close and minimise")
        for apps in mode.values():
            if not isinstance(apps, list) or not all(isinstance(a, str) for a in apps):
                raise SetupError(f'{file}: in [modes.{name}], list apps like: open = ["spotify"]')
            if unknown := [a for a in apps if a.strip().casefold() not in approved]:
                raise SetupError(f"{file}: [modes.{name}] uses {unknown[0]}, which isn't under [apps]")


# ---------- Talking to Ollama ----------


class Ollama:
    def __init__(self, url: str, model: str):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise SetupError("ollama_url must be on this PC, such as http://127.0.0.1:11434")
        if model.casefold().endswith("cloud"):
            raise SetupError(f"{model} runs on Ollama's servers, not this PC. Choose a local model.")
        self.url, self.model = url.rstrip("/"), model
        self._send_think = True
        # Ignore any system proxy, so that requests can't leave the PC that way.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _post(self, path: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        request = urllib.request.Request(
            self.url + path, json.dumps(body).encode(), {"Content-Type": "application/json"}
        )
        with self._opener.open(request, timeout=timeout) as response:
            answer = json.load(response)
        if not isinstance(answer, dict):
            raise ValueError("expected a JSON object")
        return answer

    def check(self) -> None:
        try:
            info = self._post("/api/show", {"model": self.model}, 15)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise SetupError(f"The model isn't downloaded yet. Run: ollama pull {self.model}") from exc
            raise SetupError(f"Ollama answered with an error ({exc.code}).") from exc
        except (OSError, ValueError) as exc:
            raise SetupError("I can't reach Ollama. Start the Ollama app, then try again.") from exc
        if info.get("remote_host") or info.get("remote_model"):
            raise SetupError(f"{self.model} runs on Ollama's servers, not this PC. Choose a local model.")
        if "tools" not in info.get("capabilities", ["tools"]):
            raise SetupError(f"{self.model} can't use tools. Choose one that can in settings.toml.")

    def warm_up(self) -> None:
        """Load the model now, so that the next request doesn't have to wait for it."""
        try:
            self._post("/api/chat", {"model": self.model, "messages": [], "options": MODEL_OPTIONS}, MODEL_TIMEOUT)
        except (OSError, ValueError):
            pass  # the next real request reports the problem

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        """Return the model's message. Raises ActionError with a readable reason."""
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "stream": False,
            "options": MODEL_OPTIONS,
        }
        if self._send_think:
            body["think"] = False  # quicker, and these are simple requests
        try:
            message = self._post("/api/chat", body, MODEL_TIMEOUT).get("message")
        except urllib.error.HTTPError as exc:
            reason = exc.read(2000).decode("utf-8", "replace")
            if self._send_think and exc.code == 400 and "think" in reason.casefold():
                self._send_think = False  # this model has no thinking switch
                return self.chat(messages, tools)
            raise ActionError(f"Ollama answered with an error ({exc.code}).") from exc
        except TimeoutError as exc:
            raise ActionError("The model took too long to answer.") from exc
        except ValueError as exc:
            raise ActionError("I couldn't understand Ollama's answer.") from exc
        except OSError as exc:
            raise ActionError("I lost contact with Ollama. Is it still running?") from exc
        if not isinstance(message, dict):
            raise ActionError("I couldn't understand Ollama's answer.")
        return message


# ---------- Handling a request ----------


class Assistant:
    def __init__(self, ollama: Ollama, actions: Actions, say: Callable[[str, str], None]):
        self.ollama, self.actions, self.say = ollama, actions, say
        self.missed_file = actions.missed_file
        self.settings_changed()
        self._history: deque[list[dict[str, Any]]] = deque(maxlen=REMEMBERED_REQUESTS)

    def settings_changed(self) -> None:
        self.tools = tool_definitions(list(self.actions.apps), list(self.actions.modes))

    def handle(self, text: str) -> None:
        user = {"role": "user", "content": text}
        earlier = [message for request in self._history for message in request]
        try:
            answer = self.ollama.chat([{"role": "system", "content": SYSTEM_PROMPT}, *earlier, user], self.tools)
        except ActionError as exc:
            self.say(str(exc), "")
            return

        asked = self._calls(answer.get("tool_calls"))
        calls = asked[:MAX_ACTIONS_PER_REQUEST]
        content = answer.get("content")
        reply = {"role": "assistant", "content": content.strip() if isinstance(content, str) else ""}
        if not calls:
            self.say(reply["content"] or "Sorry, I didn't get an answer to that.", "(no action taken)")
            if not reply["content"] or CANT.search(reply["content"].replace("\u2019", "'")):
                self._missed(text, "no action for this")
            self._history.append([user, reply])
            return

        reply["tool_calls"] = [{"type": "function", "function": {"name": n, "arguments": a}} for n, a in calls]
        request = [user, reply]
        for name, args in calls:
            outcome = self._run(text, name, args)
            request.append({"role": "tool", "tool_name": str(name), "content": outcome})
        if len(asked) > len(calls):
            self.say(f"That was a lot at once, so I only did the first {len(calls)}.", "")
        self._history.append(request)

    @staticmethod
    def _calls(raw: Any) -> list[tuple[Any, Any]]:
        """Pull out the requested actions. Exact repeats are dropped: pressing
        play/pause twice, for example, would undo itself."""
        calls: list[tuple[Any, Any]] = []
        for item in raw if isinstance(raw, list) else []:
            function = item.get("function") if isinstance(item, dict) else None
            if not isinstance(function, dict):
                continue
            args = function.get("arguments")
            call = (function.get("name"), {} if args is None else args)
            if call not in calls:
                calls.append(call)
        return calls

    def _run(self, text: str, name: Any, args: Any) -> str:
        """Run one action and tell the user. Returns what the model is told, which
        leaves out file names: they can contain text that reads like instructions."""
        if name == NOT_SUPPORTED:
            self.say("I can't do that yet.", self._missed(text, "no action for this"))
            return "Not done."
        try:
            result = self.actions.run(name, args)
        except ActionError as exc:
            self.say(str(exc), "")
            self._missed(text, str(exc))
            return "Not done."
        except Exception as exc:  # a fault in one action must not stop the assistant
            self.say("Something went wrong with that.", f"({type(exc).__name__}: {exc})")
            self._missed(text, f"{type(exc).__name__}: {exc}")
            return "Not done."
        self.say(result.spoken, result.detail)
        return "Done."

    def _missed(self, text: str, reason: str) -> str:
        """Add a request to the list of things it couldn't do. Returns a note for the user."""
        if self.actions.dry_run:
            return "(Test mode: I would add this to your list of missed requests.)"
        path = self.missed_file
        try:
            if path.exists() and path.stat().st_size > MAX_MISSED_BYTES:
                return "(Your list of missed requests is full.)"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"{datetime.now():%Y-%m-%d %H:%M} | {' '.join(text.split())} | {' '.join(reason.split())}\n")
        except OSError:
            return "(I couldn't add this to your list of missed requests.)"
        return "(Added to your list of missed requests.)"


# ---------- Starting up ----------


def check(ollama: Ollama, apps: dict[str, str]) -> bool:
    ready = True
    try:
        ollama.check()
        print(f"OK       Ollama is running and {ollama.model} is ready")
    except SetupError as exc:
        ready = False
        print(f"PROBLEM  {exc}")
    try:
        installed = {name.casefold() for name in start_menu_apps()}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        print("PROBLEM  I couldn't read the Start menu (this only works on Windows)")
        return False
    for name in apps.values():
        if name.casefold() in installed:
            print(f"OK       {name} is in the Start menu")
        else:
            ready = False
            print(f"PROBLEM  {name} isn't in the Start menu. Change it in the settings")
    return ready


def typed_requests():
    print('Type a request, or "quit" to stop.')
    while True:
        try:
            text = input("> ").strip()
        except EOFError:
            return
        if text.casefold() in ("quit", "exit"):
            return
        if text:
            yield text


def spoken_requests(listener: Any, key: str, interrupt: Callable[[], None]):
    print(f"Hold {key} and speak. Press Ctrl+C to stop.")
    while True:
        try:
            audio = listener.record(interrupt)
            text = listener.transcribe(audio) if audio is not None else ""
        except Exception as exc:  # such as a microphone being unplugged
            raise SetupError(f"The microphone stopped working: {exc}") from exc
        if text:
            print(f"You said: {text}")
            yield text


def run(args: argparse.Namespace) -> int:
    changes_file = args.settings.with_name(user_settings.FILE_NAME)
    settings, problem = load_changes(load_settings(args.settings), changes_file)
    voice_settings = settings["voice"]
    ollama = Ollama(settings["ollama_url"], settings["model"])
    if args.check:
        return 0 if check(ollama, settings["apps"]) else 1
    if args.app:
        import app_bridge

        return app_bridge.run(settings, ollama, changes_file, problem)
    if problem:
        print(problem)
    ollama.check()

    talk = args.talk or (voice_settings["push_to_talk"] and not args.type)
    speak = args.speak or (voice_settings["spoken_replies"] and not args.quiet)
    speaker = listener = None
    if talk or speak:
        try:
            import voice

            print("Loading voice...")
            if speak:
                speaker = voice.Speaker(voice_settings["voice"], voice_settings["speed"])
            if talk:
                listener = voice.Listener(voice_settings["whisper_model"], voice_settings["talk_key"])
        except Exception as exc:
            raise SetupError(f"Voice isn't ready: {exc}\nRun setup.ps1 -Voice, or use --type --quiet.") from exc

    def say(spoken: str, detail: str = "") -> None:
        print(spoken + (f"\n{detail}" if detail else ""), flush=True)
        if speaker:
            speaker.say(spoken)

    actions = Actions(settings, lambda text: say(f"\n{text}"), dry_run=args.dry_run)
    assistant = Assistant(ollama, actions, say)
    if args.dry_run:
        print("Test mode: nothing will be opened, pressed, searched, timed or written.")
    if listener:
        requests = spoken_requests(listener, voice_settings["talk_key"], speaker.stop if speaker else lambda: None)
    else:
        requests = typed_requests()
    try:
        for text in requests:
            assistant.handle(text)
    except KeyboardInterrupt:
        print()
    if count := actions.timers_running():
        print(f"Stopping. Timers cancelled: {count}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A small local assistant that can do a short list of things.")
    parser.add_argument("--dry-run", action="store_true", help="say what would happen, without doing it")
    parser.add_argument("--check", action="store_true", help="check that everything is ready, then stop")
    parser.add_argument("--app", action="store_true", help=argparse.SUPPRESS)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--talk", action="store_true", help="hold a key and speak")
    source.add_argument("--type", action="store_true", help="type requests (the default)")
    sound = parser.add_mutually_exclusive_group()
    sound.add_argument("--speak", action="store_true", help="read replies aloud")
    sound.add_argument("--quiet", action="store_true", help="only print replies (the default)")
    parser.add_argument("--settings", type=Path, default=HERE / "settings.toml", help=argparse.SUPPRESS)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # odd characters in file names mustn't crash it
    try:
        return run(parser.parse_args(argv))
    except SetupError as exc:
        print(exc, file=sys.stderr)  # the desktop app shows this too
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
