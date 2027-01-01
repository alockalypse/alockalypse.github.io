# Vesper, a PC assistant

A small assistant for a Windows PC that runs locally. You type a request (or speak), a model in [Ollama](https://ollama.com) picks an action, and the program carries it out.

It can do these things:

| Ask for | What it does |
|---|---|
| "open Spotify" | Opens an app from your approved list |
| "close Spotify" | Closes that app's windows, like clicking the X |
| "minimise Spotify" | Minimises that app's windows |
| "show Discord" | Brings its window to the front, or opens it |
| "gaming mode" | Opens, closes and minimises the apps you chose for that mode |
| "pause the music", "next song" | Presses the play/pause, next or previous media key |
| "volume 30", "turn it down", "mute" | Changes the PC's volume |
| "set a 10 minute timer for pasta" | Counts down, then tells you |
| "how long is left?", "cancel the pasta timer" | Checks or cancels timers |
| "find my tax return" | Lists files with those words in the name |
| "make a note to buy milk" | Adds a line to one notes file |

If it can't do something, it adds your request to `vesper-missed.txt` in your user folder, as ideas for what to add next. Only requests meant for it are listed, and the file stays on your PC. The settings window shows the list too.

Closing is never forced, so an app can still ask about unsaved work. Some apps, such as Discord and Steam, may keep running in the tray.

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

## The desktop app

A small Rust window for running the assistant without PowerShell. It needs [Rust](https://rustup.rs) to build it, and the voice parts above for the microphone.

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Voice -App
```

Then open Vesper from the Start menu.

- **The bar:** type a request and press Enter, or click the ring to start and stop listening. The arrow shows earlier replies and the three dots open the options. Drag it by any empty part.
- **The icon by the clock:** click it to show or hide the bar, or right-click it for the settings and to close Vesper. **Minimise** hides the bar there. Windows may keep the icon behind the **^** arrow until you drag it out.
- **Shortcut:** press Ctrl+Shift+F9 in any program to start listening, and again to send what you said. It beeps when it starts and stops. Listening also stops by itself after 30 seconds. You can change it or turn it off in the settings.
- **Listen for "Vesper":** once turned on, say "Vesper, open Spotify" in one go, or "Vesper", wait for the beep, then ask. It starts off, because it keeps the microphone open. Phrases that don't start with the word are thrown away, and no sound is saved or leaves the PC. You can change the word in the settings.
- **Dictation:** say "type" and then your words, or just "dictate" to keep going until you say "stop dictating", press the shortcut, or pause for 30 seconds. It types your exact words wherever the cursor is, a second or two after each pause. It never presses Enter, and it stops if you change window.
- **Floating island:** a glowing ring at the top of the main screen that opens out to show what it hears and does. Clicks go through it. While the trigger word is on, a dim ring stays as a sign that the microphone is open. Games in exclusive full screen may hide it, so use borderless.
- **Settings:** open them from the three dots. Press **Save** and they are used straight away, without a restart.

The app loads the model when it opens and when you start listening, so replies are quicker. Ollama frees the graphics memory after about 5 minutes without use. The shortcut works while the bar is hidden. Opening Vesper again shows the one that is running. Closing it stops the assistant and any timers.

## Change the settings

In the app, the settings window has:

- **General:** the trigger word, the shortcut (click it and press the keys), the floating island and test mode
- **Apps:** search your Start menu to add one, and choose what you call it
- **Modes:** name a mode, then choose which apps it opens, closes or minimises
- **Voice:** spoken replies, the voice and its speed
- **Files:** the folders it searches, and the file that notes are added to
- **Missed requests:** what it couldn't do

Your choices are kept in `my-settings.json`, which Git ignores. The defaults are in `settings.toml`, along with a few things that the window leaves out, such as the model, and the PowerShell options. `assistant.py --check` checks that everything is ready.

## What goes online

Setup downloads Python packages, the Ollama model, and speech models from GitHub and Hugging Face. After that, the assistant only talks to Ollama on this PC. It refuses an Ollama address on another computer, and Ollama's cloud models.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover tests
```

The tests use a stand-in for Ollama, so they need no model, microphone or graphics card.
