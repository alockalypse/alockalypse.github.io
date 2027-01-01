# PC assistant

A small assistant for a Windows PC that runs locally. You type a request (or hold a key and speak), a model in [Ollama](https://ollama.com) picks an action, and the program carries it out.

It can do five things:

| Ask for | What it does |
|---|---|
| "open Spotify" | Opens an app from your approved list |
| "pause the music" | Presses the play/pause media key |
| "set a 10 minute timer for pasta" | Counts down, then tells you |
| "find my tax return" | Lists files with those words in the name |
| "make a note to buy milk" | Adds a line to one notes file |

Nothing in it can delete, send or buy. It can't run commands, and it never opens a file or web address chosen by the model. Every request is checked in `actions.py`, whatever the model says.

## Set up

You need Python 3.11 to 3.14 (with the `py` launcher) and Ollama. In PowerShell, in this folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```

This downloads the model, which is about 6.6 GB. The last lines show whether each approved app was found in your Start menu.

## Use it

Start in test mode, which says what it would do without doing it:

```powershell
.\.venv\Scripts\python.exe assistant.py --dry-run
```

Then leave out `--dry-run` to use it for real. Type `quit` to stop. Timers only run while it is open.

## Turn on voice

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Voice
.\.venv\Scripts\python.exe assistant.py --talk --speak --dry-run
```

Hold **right Ctrl**, speak, then let go. The microphone is only open while the key is held. `--talk` and `--speak` work separately too. To have them on every time, change `push_to_talk` and `spoken_replies` in `settings.toml`.

## Change the settings

Approved apps, search folders, the notes file, the model and the talk key are in `settings.toml`. An app's name there must match its name in the Start menu. To check your changes:

```powershell
.\.venv\Scripts\python.exe assistant.py --check
```

If you commit from this folder, check `settings.toml` first, because your own paths would be in it.

## What goes online

Setup downloads Python packages, the Ollama model, and speech models from GitHub and Hugging Face. After that, the assistant only talks to Ollama on this PC. It refuses an Ollama address on another computer, and Ollama's cloud models.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover tests
```

The tests use a stand-in for Ollama, so they need no model, microphone or graphics card.
