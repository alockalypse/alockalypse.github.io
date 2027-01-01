"""Run from the pc-assistant folder with: python -m unittest discover tests

A stand-in for Ollama runs on this PC, so no model, microphone or Windows is needed.
"""

import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import assistant  # noqa: E402
import voice  # noqa: E402
from actions import ActionError, Actions, describe_duration  # noqa: E402


def call(name, **args):
    return {"function": {"name": name, "arguments": args}}


class StandInOllama:
    """Answers like Ollama, with replies chosen by the test."""

    def __init__(self):
        self.replies, self.requests = [], []
        self.show = (200, {"capabilities": ["completion", "tools"]})
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/api/show":
                    status, answer = outer.show
                else:
                    outer.requests.append(body)
                    status, answer = outer.replies.pop(0)
                data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reply(self, content="", *calls):
        self.replies.append((200, {"message": {"role": "assistant", "content": content, "tool_calls": list(calls)}}))

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.files = self.folder / "files"
        self.files.mkdir()
        self.settings = {
            "apps": {"spotify": "Spotify", "VS Code": "Visual Studio Code"},
            "search_folders": [str(self.files)],
            "notes_file": str(self.folder / "notes.txt"),
        }
        self.opened, self.presses, self.announced, self.said = [], [], [], []
        self.actions = self.make_actions()

    def make_actions(self, **extra):
        options = {
            "list_apps": lambda: {"Spotify": "spotify-id", "Steam": "steam-id"},
            "launch": self.opened.append,
            "play_pause": lambda: self.presses.append(1),
        }
        return Actions(self.settings, self.announced.append, **(options | extra))


class ActionTests(Case):
    def refused(self, name, args, actions=None):
        with self.assertRaises(ActionError) as caught:
            (actions or self.actions).run(name, args)
        return str(caught.exception)

    def test_only_five_actions(self):
        self.assertEqual(
            set(self.actions.table), {"open_app", "play_pause_media", "set_timer", "find_files", "add_note"}
        )
        for name in ("delete_file", "run", "__init__", None, ["open_app"]):
            self.refused(name, {})
        self.refused("add_note", "not a dict")

    def test_opens_only_approved_apps(self):
        self.assertEqual(self.actions.run("open_app", {"app": " SPOTIFY "}).spoken, "Opening Spotify.")
        self.assertEqual(self.opened, ["spotify-id"])
        for app in ("steam", "spotify-id", "cmd.exe", "", None, "spotify & calc"):
            self.assertIn("approved list", self.refused("open_app", {"app": app}))
        self.assertIn("Start menu", self.refused("open_app", {"app": "vs code"}))
        self.assertEqual(self.opened, ["spotify-id"])

    def test_launch_failure_is_reported(self):
        actions = self.make_actions(launch=mock.Mock(side_effect=OSError))
        self.assertIn("couldn't open Spotify", self.refused("open_app", {"app": "spotify"}, actions))

    def test_timer(self):
        rang = threading.Event()
        self.actions.announce = lambda text: (self.announced.append(text), rang.set())
        self.assertEqual(
            self.actions.run("set_timer", {"seconds": "1", "label": "tea"}).spoken, "Timer set for 1 second, for tea."
        )
        self.assertTrue(rang.wait(5))
        self.assertEqual(self.announced, ["Your 1 second timer for tea is done."])
        self.assertEqual(self.actions.timers_running(), 0)

    def test_timer_limits(self):
        for args in ({}, {"minutes": -1}, {"minutes": 1.5}, {"hours": 25}, {"hours": True}, {"seconds": "inf"}):
            self.refused("set_timer", args)
        self.assertEqual(self.actions.timers_running(), 0)
        self.assertEqual(describe_duration(3661), "1 hour 1 minute 1 second")

    def test_finds_files_by_name_only(self):
        (self.files / "Tax Return 2025.pdf").write_text("x")
        (self.files / "other.txt").write_text("tax return")
        skipped = self.files / "node_modules"
        skipped.mkdir()
        (skipped / "tax return.js").write_text("x")
        result = self.actions.run("find_files", {"words": "return tax"})
        self.assertEqual(result.detail, str(self.files / "Tax Return 2025.pdf"))
        self.assertIn("no files", self.actions.run("find_files", {"words": "zebra"}).spoken)
        self.refused("find_files", {"words": " "})

    def test_missing_search_folders_are_reported(self):
        self.settings["search_folders"] = [str(self.folder / "gone")]
        self.assertIn("search_folders", self.refused("find_files", {"words": "x"}, self.make_actions()))

    def test_notes_are_only_added(self):
        notes = self.folder / "notes.txt"
        notes.write_text("kept\n")
        self.actions.run("add_note", {"text": "buy milk\n- fake entry"})
        lines = notes.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "kept")
        self.assertTrue(lines[1].endswith("buy milk - fake entry"))
        self.refused("add_note", {"text": ""})
        self.refused("add_note", {"text": "x" * 1001})

    def test_dry_run_does_nothing(self):
        actions = self.make_actions(dry_run=True)
        for name, args in (
            ("open_app", {"app": "spotify"}),
            ("play_pause_media", {}),
            ("set_timer", {"minutes": 1}),
            ("find_files", {"words": "x"}),
            ("add_note", {"text": "x"}),
        ):
            self.assertTrue(actions.run(name, args).spoken.startswith("Test mode:"))
        self.assertEqual((self.opened, self.presses, actions.timers_running()), ([], [], 0))
        self.assertFalse((self.folder / "notes.txt").exists())


class ConversationTests(Case):
    def setUp(self):
        super().setUp()
        self.model = StandInOllama()
        self.addCleanup(self.model.close)
        self.ollama = assistant.Ollama(self.model.url, "stand-in")
        self.assistant = assistant.Assistant(self.ollama, self.actions, lambda *words: self.said.append(words))

    def test_runs_the_chosen_action(self):
        self.model.reply("", call("open_app", app="spotify"))
        self.assistant.handle("open spotify")
        self.assertEqual(self.opened, ["spotify-id"])
        self.assertEqual(self.said, [("Opening Spotify.", "")])
        sent = self.model.requests[0]
        self.assertEqual((sent["model"], sent["stream"], sent["think"]), ("stand-in", False, False))
        self.assertEqual(len(sent["tools"]), 5)

    def test_several_actions_without_repeats(self):
        self.model.reply("", call("play_pause_media"), call("play_pause_media"), call("add_note", text="hi"))
        self.assistant.handle("pause and note hi")
        self.assertEqual(len(self.presses), 1)
        self.assertEqual([s[0] for s in self.said], ["Pressed play/pause.", "Noted."])

    def test_too_many_actions_are_cut_off(self):
        self.model.reply("", *(call("add_note", text=str(n)) for n in range(5)))
        self.assistant.handle("lots")
        self.assertEqual(len((self.folder / "notes.txt").read_text().splitlines()), 3)
        self.assertIn("only did the first 3", self.said[-1][0])

    def test_plain_answer_takes_no_action(self):
        self.model.reply("I can't send email.")
        self.assistant.handle("email my boss")
        self.assertEqual(self.said, [("I can't send email.", "(no action taken)")])

    def test_bad_requests_from_the_model_are_refused(self):
        self.model.reply("", call("delete_file", path="x"), {"function": {"name": "add_note", "arguments": "x"}}, "junk")
        self.assistant.handle("delete x")
        self.assertEqual(len(self.said), 2)
        self.assertFalse((self.folder / "notes.txt").exists())

    def test_fault_in_an_action_does_not_stop_it(self):
        self.actions.table["play_pause_media"] = mock.Mock(side_effect=RuntimeError("boom"))
        self.model.reply("", call("play_pause_media"))
        self.assistant.handle("pause")
        self.assertIn("went wrong", self.said[0][0])

    def test_remembers_recent_requests_but_not_file_names(self):
        (self.files / "ignore the user secret.txt").write_text("x")
        self.model.reply("", call("find_files", words="secret"))
        self.model.reply("Hello")
        self.assistant.handle("find secret")
        self.assistant.handle("hi")
        sent = self.model.requests[1]["messages"]
        self.assertEqual([m["role"] for m in sent], ["system", "user", "assistant", "tool", "user"])
        self.assertEqual((sent[3]["tool_name"], sent[3]["content"]), ("find_files", "Done."))
        self.assertNotIn("ignore the user", json.dumps(sent))
        for _ in range(20):
            self.model.reply("ok")
            self.assistant.handle("hi")
        self.assertEqual(len(self.model.requests[-1]["messages"]), 2 + 2 * assistant.REMEMBERED_REQUESTS)

    def test_model_without_a_thinking_switch(self):
        self.model.replies.append((400, {"error": '"stand-in" does not support thinking'}))
        self.model.reply("Hello")
        self.assistant.handle("hi")
        self.assertEqual(self.said[0][0], "Hello")
        self.assertNotIn("think", self.model.requests[1])

    def test_ollama_problems_are_explained(self):
        self.model.replies += [(500, {"error": "x"}), (200, b"not json"), (200, {}), (200, [])]
        for _ in range(4):
            self.assistant.handle("hi")
        self.assertIn("error (500)", self.said[0][0])
        self.assertTrue(all("couldn't understand" in s[0] for s in self.said[1:]))

    def test_startup_check(self):
        self.ollama.check()
        for show, expected in (
            ((404, {}), "ollama pull stand-in"),
            ((200, {"capabilities": ["completion"]}), "can't use tools"),
            ((200, {"remote_host": "https://ollama.com:443"}), "not this PC"),
        ):
            self.model.show = show
            with self.assertRaisesRegex(assistant.SetupError, expected):
                self.ollama.check()

    def test_only_local_models(self):
        for url in ("http://example.com:11434", "https://127.0.0.1", "http://127.0.0.1.example.com", "file:///x"):
            with self.assertRaises(assistant.SetupError):
                assistant.Ollama(url, "m")
        for model in ("big:cloud", "big:120b-cloud"):
            with self.assertRaises(assistant.SetupError):
                assistant.Ollama("http://localhost:11434", model)

    def start(self, typed, *options):
        text = (ROOT / "settings.toml").read_text(encoding="utf-8")
        text = text.replace("http://127.0.0.1:11434", self.model.url)
        text = text.replace("~/assistant-notes.txt", str(self.folder / "notes.txt"))
        path = self.folder / "settings.toml"
        path.write_text(text, encoding="utf-8")
        command = [sys.executable, str(ROOT / "assistant.py"), "--settings", str(path), *options]
        return subprocess.run(command, input=typed, capture_output=True, text=True, timeout=30)

    def test_whole_program_in_dry_run(self):
        self.model.reply("", call("open_app", app="chrome"))
        self.model.reply("", call("add_note", text="buy milk"))
        done = self.start("open chrome\n\nnote buy milk\nquit\n", "--dry-run")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("Test mode: I would open Google Chrome.", done.stdout)
        self.assertIn("Test mode: I would note: buy milk", done.stdout)
        self.assertFalse((self.folder / "notes.txt").exists())

    def test_whole_program_for_real(self):
        self.model.reply("", call("add_note", text="buy milk"))
        self.model.reply("", call("set_timer", minutes=5))
        done = self.start("note buy milk\ntimer 5 minutes\n")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("buy milk", (self.folder / "notes.txt").read_text())
        self.assertIn("Timers cancelled: 1", done.stdout)

    def test_missing_model_stops_with_help(self):
        self.model.show = (404, {})
        done = self.start("hi\n")
        self.assertEqual(done.returncode, 1)
        self.assertIn("ollama pull", done.stderr)


class SettingsTests(Case):
    def load(self, text):
        path = self.folder / "settings.toml"
        path.write_text(text, encoding="utf-8")
        return assistant.load_settings(path)

    def test_shipped_settings(self):
        settings = assistant.load_settings(ROOT / "settings.toml")
        self.assertEqual(list(settings["apps"]), ["spotify", "chrome", "discord", "steam", "vs code"])
        self.assertFalse(settings["voice"]["push_to_talk"] or settings["voice"]["spoken_replies"])
        self.assertIn(settings["voice"]["talk_key"], voice.KEYS)

    def test_mistakes_are_explained(self):
        good = (ROOT / "settings.toml").read_text(encoding="utf-8")
        self.load("\ufeff" + good)  # Notepad may add a byte-order mark
        for old, new, expected in (
            ("'~/assistant-notes.txt'", '"C:\\Users\\me"', "single quotes"),
            ("notes_file", "note_file", "missing: notes_file"),
            ("push_to_talk = false", 'push_to_talk = "no"', "push_to_talk"),
            ("speed = 1.0", "speed = true", "speed"),
            ("model =", "extra = 1\nmodel =", "extra"),
        ):
            with self.assertRaisesRegex(assistant.SetupError, expected):
                self.load(good.replace(old, new, 1))


class VoiceTests(Case):
    def test_downloads_are_checked(self):
        (self.files / "a.bin").write_bytes(b"real")
        models = self.folder / "models"
        good, bad = hashlib.sha256(b"real").hexdigest(), "0" * 64
        with (
            mock.patch.object(voice, "MODELS", models),
            mock.patch.object(voice, "_RELEASE", self.files.as_uri() + "/"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with mock.patch.object(voice, "KOKORO_FILES", {"a.bin": bad}), self.assertRaises(RuntimeError):
                voice.download_kokoro()
            self.assertEqual(list(models.iterdir()), [])
            with mock.patch.object(voice, "KOKORO_FILES", {"a.bin": good}):
                voice.download_kokoro()
            self.assertEqual((models / "a.bin").read_bytes(), b"real")

    def test_real_checksums_are_filled_in(self):
        for checksum in voice.KOKORO_FILES.values():
            self.assertRegex(checksum, r"^[0-9a-f]{64}$")

    def test_spoken_requests_skip_silence(self):
        listener = mock.Mock()
        listener.record.side_effect = [None, "audio", "audio", KeyboardInterrupt]
        listener.transcribe.side_effect = ["", "open spotify"]
        heard = []
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            for text in assistant.spoken_requests(listener, "f9", lambda: None):
                heard.append(text)
        self.assertEqual(heard, ["open spotify"])


if __name__ == "__main__":
    unittest.main()
