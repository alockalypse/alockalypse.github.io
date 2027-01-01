"""The parts that talk to Windows. Each does one fixed thing. Nothing here decides
whether something is allowed: that is up to actions.py.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

PLAY_PAUSE, NEXT_TRACK, PREVIOUS_TRACK = 0xB3, 0xB0, 0xB1

# Apps whose windows belong to a different program from the one that starts them.
WINDOW_PROGRAMS = {"steam.exe": "steamwebhelper.exe"}


class ActionError(Exception):
    """A request that was refused or didn't work. The message is shown to the user."""


def _need_windows() -> None:
    if sys.platform != "win32":
        raise ActionError("That only works on Windows.")


# ---------- Apps and their windows ----------


def start_menu_apps() -> dict[str, str]:
    """Start menu name -> app ID, from Windows itself. The command is fixed text."""
    done = _powershell("ConvertTo-Json -Compress -InputObject @(Get-StartApps | Select-Object Name,AppID)")
    return {item["Name"]: item["AppID"] for item in done}


def _powershell(script: str) -> list[dict[str, str]]:
    """Run one of the fixed scripts in this file, which answers in JSON."""
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script
    done = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        timeout=20,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(done.stdout.decode("utf-8-sig"))


def installed_apps() -> list[dict[str, str]]:
    """The Start menu again, with a guess at the program behind each app's windows."""
    done = _powershell(
        "function Store-Program($id, $name) {"  # a Store app's program is named in its manifest
        "  $family, $app = $id -split '!';"
        "  $package = Get-AppxPackage -Name ($family -replace '_[^_]*$') | Select-Object -First 1;"
        "  if (-not $package) { return '' };"
        # The manifest can name a small starter, as Spotify's does, so prefer a program with the app's own name.
        "  if ($name -match '^[\\w .+-]+$' -and (Test-Path -LiteralPath (Join-Path $package.InstallLocation ($name + '.exe')))) {"
        "    return $name + '.exe' };"
        "  [xml]$manifest = Get-Content -LiteralPath (Join-Path $package.InstallLocation 'AppxManifest.xml');"
        "  [string]($manifest.Package.Applications.Application | Where-Object Id -eq $app).Executable };"
        "$items = (New-Object -ComObject Shell.Application).NameSpace('shell:AppsFolder').Items();"
        "ConvertTo-Json -Compress -InputObject @($items | ForEach-Object { [pscustomobject]@{"
        "name = $_.Name; id = $_.Path;"
        "target = $(if ($_.Path -like '*_*!*') { try { Store-Program $_.Path $_.Name } catch { '' } }"
        "  else { [string]$_.ExtendedProperty('System.Link.TargetParsingPath') });"
        "arguments = [string]$_.ExtendedProperty('System.Link.Arguments') } })"
    )
    apps = {
        item["name"]: guess_program(item["id"], item["target"] or "", item["arguments"])
        for item in done
        if not re.search(r"\buninstall", item["name"], re.I)
        and ((item["target"] or "").casefold().endswith(".exe") or not item["target"])  # not a web page or manual
    }
    return [{"name": name, "program": apps[name]} for name in sorted(apps, key=str.casefold)]


def guess_program(app_id: str, target: str, arguments: str) -> str:
    """Empty if there's no telling, as for Store apps. The user can then choose it."""
    started = re.search(r'--processStart[ =]+"?([^"\\/]+?\.exe)', arguments, re.I)  # how Discord and others start
    if started:
        return started[1]
    for path in (target, app_id):
        program = re.split(r"[\\/]", path)[-1]
        if program.casefold().endswith(".exe") and program.casefold() != "update.exe":
            return WINDOW_PROGRAMS.get(program.casefold(), program)
    return ""


def open_programs() -> list[str]:
    """The programs that have a window open now."""
    found = {program.casefold(): program for _, program in _windows() if program}
    return sorted(found.values(), key=str.casefold)


def launch_app_id(app_id: str) -> None:
    explorer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
    subprocess.Popen([str(explorer), "shell:AppsFolder\\" + app_id], close_fds=True)


def _windows_of(process: str) -> list[int]:
    """The normal, visible windows belonging to one program, such as Spotify.exe."""
    return [window for window, program in _windows() if program.casefold() == process.casefold()]


def _windows() -> list[tuple[int, str]]:
    """Every normal, visible window and its program. The one used most recently is first."""
    _need_windows()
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

    windows: list[tuple[int, str]] = []

    def visit(window: int, _: int) -> bool:
        main_window = not user32.GetWindow(window, 4)  # 4 = its owner; pop-ups have one
        if main_window and user32.IsWindowVisible(window) and user32.GetWindowTextLengthW(window):
            windows.append((window, program(window)))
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


def show_window(process: str) -> bool:
    """Bring an app's window to the front. False if it has no window."""
    windows = _windows_of(process)
    if not windows:
        return False
    from ctypes import wintypes as w

    user32 = ctypes.WinDLL("user32")
    user32.IsIconic.argtypes = user32.SetForegroundWindow.argtypes = [w.HWND]
    user32.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
    user32.GetForegroundWindow.restype = w.HWND
    window = windows[0]  # the one used most recently
    if user32.IsIconic(window):
        user32.ShowWindow(window, 9)  # SW_RESTORE
    # Windows only lets the program that had the last input change the front window, so
    # first send an empty mouse event, which moves and presses nothing.
    _send_input([_Input()])
    user32.SetForegroundWindow(window)
    for _ in range(50):  # it takes Windows a few milliseconds
        if user32.GetForegroundWindow() == window:
            return True
        time.sleep(0.01)
    raise ActionError("Windows wouldn't bring it to the front.")


# ---------- Keys ----------


class _Keyboard(ctypes.Structure):
    _fields_ = [
        ("key", ctypes.c_uint16),
        ("scan", ctypes.c_uint16),
        ("flags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("extra", ctypes.c_size_t),
    ]


class _Mouse(ctypes.Structure):  # only here because it sets the size of _Input
    _fields_ = [
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
        ("data", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("extra", ctypes.c_size_t),
    ]


class _Either(ctypes.Union):
    _fields_ = [("keyboard", _Keyboard), ("mouse", _Mouse)]


class _Input(ctypes.Structure):
    _anonymous_ = ("either",)
    _fields_ = [("kind", ctypes.c_uint32), ("either", _Either)]


def _send_input(inputs: list[_Input]) -> int:
    array = (_Input * len(inputs))(*inputs)
    return ctypes.WinDLL("user32").SendInput(len(inputs), ctypes.byref(array), ctypes.sizeof(_Input))


def _key(key: int = 0, scan: int = 0, flags: int = 0) -> _Input:
    return _Input(kind=1, keyboard=_Keyboard(key=key, scan=scan, flags=flags))


def press_media_key(key: int) -> None:
    _need_windows()
    _send_input([_key(key), _key(key, flags=2)])


def text_as_keys(text: str) -> list[_Input]:
    """Key presses that type the text itself. Control characters, such as Enter, are left out."""
    units = "".join(c for c in text if c.isprintable()).encode("utf-16-le")
    codes = [int.from_bytes(units[i : i + 2], "little") for i in range(0, len(units), 2)]
    return [_key(scan=code, flags=4 | up) for code in codes for up in (0, 2)]  # 4 = a character, 2 = key up


def front_window() -> int:
    """Identifies the window in use, to notice when it changes."""
    _need_windows()
    from ctypes import wintypes as w

    get = ctypes.WinDLL("user32").GetForegroundWindow
    get.restype = w.HWND
    return get() or 0


def type_text(text: str) -> None:
    """Type into whatever has the cursor."""
    _need_windows()
    keys = text_as_keys(text)
    if _send_input(keys) != len(keys):
        raise ActionError("Windows wouldn't let me type there.")


# ---------- Volume ----------


def _method(thing: ctypes.c_void_p, index: int, *types):
    """One method of a Windows COM object, by its place in the object's table."""
    table = ctypes.cast(thing, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    function = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *types)(table[index])
    return lambda *args: function(thing, *args)


def _release(thing: ctypes.c_void_p) -> None:
    if thing:
        _method(thing, 2)()


def set_volume(level: int | None = None, change: int = 0, mute: bool | None = None) -> int:
    """Set the main volume to a level, or change it by an amount. Returns the new level, 0 to 100."""
    _need_windows()

    def guid(text: str):
        return ctypes.create_string_buffer(uuid.UUID(text).bytes_le, 16)

    pointer, number = ctypes.c_void_p, ctypes.c_uint32
    ole32 = ctypes.OleDLL("ole32")
    ctypes.WinDLL("ole32").CoInitializeEx(None, 0)  # may already be done on this thread, which is fine
    devices, device, volume = pointer(), pointer(), pointer()
    try:
        ole32.CoCreateInstance(
            guid("BCDE0395-E52F-467C-8E3D-C4579291692E"),  # MMDeviceEnumerator
            None,
            23,
            guid("A95664D2-9614-4F35-A746-DE8DB63617E6"),
            ctypes.byref(devices),
        )
        _method(devices, 4, number, number, pointer)(0, 1, ctypes.addressof(device))  # the default speakers
        _method(device, 3, pointer, number, pointer, pointer)(
            ctypes.addressof(wanted := guid("5CDF2C82-841E-4546-9722-0CF74078229A")),  # IAudioEndpointVolume
            23,
            None,
            ctypes.addressof(volume),
        )
        del wanted
        now = ctypes.c_float()
        _method(volume, 9, pointer)(ctypes.addressof(now))
        target = round(now.value * 100) if level is None else level
        target = max(0, min(100, target + change))
        if level is not None or change:
            _method(volume, 7, ctypes.c_float, pointer)(target / 100, None)
        if mute is not None:
            _method(volume, 14, ctypes.c_int, pointer)(int(mute), None)
        return target
    except OSError as exc:
        raise ActionError("I couldn't change the volume.") from exc
    finally:
        for thing in (volume, device, devices):
            _release(thing)
