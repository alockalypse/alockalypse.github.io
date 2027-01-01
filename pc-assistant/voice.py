"""Microphone, Whisper speech-to-text and Kokoro speech. All on this PC.

The microphone is only open while the talk key is held down or, in the app, between
turning listening on and off. It always closes after MAX_RECORD_SECONDS.

The one exception is the trigger word, which is off until you turn it on in the app. It
needs the microphone open all the time. Sound is only ever held in memory, and anything
that doesn't start with the word is thrown away.
"""

from __future__ import annotations

import ctypes
import hashlib
import queue
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterator

MODELS = Path(__file__).resolve().parent / "models"
SAMPLE_RATE = 16000
MAX_RECORD_SECONDS = 30
MIN_RECORD_SECONDS = 0.3

# Cutting continuous sound into phrases, for the trigger word.
BLOCK = 512  # samples, 32 ms
CHECK_BLOCKS = 8  # look for speech every 256 ms
END_CHECKS = 3  # this many checks without speech end a phrase
MAX_PHRASE_SECONDS = 10  # longer is a conversation, not a request

_RELEASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
# File name -> expected SHA-256. A download that doesn't match is thrown away.
KOKORO_FILES = {
    "kokoro-v1.0.onnx": "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5",
    "voices-v1.0.bin": "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
}
KEYS = {f"f{n}": 0x6F + n for n in range(1, 13)} | {"right ctrl": 0xA3, "scroll lock": 0x91, "pause": 0x13}


def sha256(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def download_kokoro() -> None:
    MODELS.mkdir(exist_ok=True)
    for name, expected in KOKORO_FILES.items():
        target = MODELS / name
        if target.exists() and sha256(target) == expected:
            print(f"  {name}: already downloaded")
            continue
        print(f"  {name}: downloading...")
        partial = target.with_suffix(".partial")
        with urllib.request.urlopen(_RELEASE + name, timeout=60) as response, partial.open("wb") as out:
            while chunk := response.read(1 << 20):
                out.write(chunk)
        if sha256(partial) != expected:
            partial.unlink()
            raise RuntimeError(f"{name} didn't match its expected checksum, so it was discarded")
        partial.replace(target)


def load_whisper(name: str, *, offline: bool) -> Any:
    from faster_whisper import WhisperModel

    # CPU on purpose: quick enough for short commands, and it leaves the graphics
    # card to the language model without needing extra CUDA files on Windows.
    return WhisperModel(
        name, device="cpu", compute_type="int8", download_root=str(MODELS), local_files_only=offline
    )


class PhraseCutter:
    """Turns a stream of sound into separate phrases, each ending with a short silence."""

    def __init__(self, has_speech: Callable[[Any], bool], keep_long: Callable[[], bool] = lambda: False):
        """Phrases that are too long are dropped, or cut into pieces while keep_long() is true."""
        self._has_speech, self._keep_long = has_speech, keep_long
        self.reset()

    def reset(self) -> None:
        self._blocks: list[Any] = []
        self._since_check = self._quiet = 0
        self.hearing = self._too_long = False

    def feed(self, block: Any) -> Any:
        """Add one BLOCK of samples. Returns a phrase when one has just ended."""
        import numpy

        self._blocks.append(block)
        self._since_check += 1
        if self._since_check < CHECK_BLOCKS:
            return None
        self._since_check = 0
        # Includes the previous blocks, because the detector needs a run-up.
        speech = self._has_speech(numpy.concatenate(self._blocks[-3 * CHECK_BLOCKS :]))
        if speech:
            self.hearing, self._quiet = True, 0
        elif self.hearing:
            self._quiet += 1
        if not self.hearing:
            del self._blocks[: -2 * CHECK_BLOCKS]  # keep a little, so the first sound isn't lost
        elif self._quiet >= END_CHECKS:
            phrase = None if self._too_long else numpy.concatenate(self._blocks)
            self.reset()
            return phrase
        elif len(self._blocks) * BLOCK > MAX_PHRASE_SECONDS * SAMPLE_RATE:
            if self._keep_long():
                phrase = numpy.concatenate(self._blocks)
                self.reset()
                self.hearing = True
                return phrase
            self._too_long = True
            del self._blocks[: -3 * CHECK_BLOCKS]
        return None


class Speaker:
    """Reads replies aloud, one at a time, on its own thread."""

    def __init__(self, voice: str, speed: float):
        import sounddevice
        from kokoro_onnx import Kokoro

        self._sd = sounddevice
        self._kokoro = Kokoro(str(MODELS / "kokoro-v1.0.onnx"), str(MODELS / "voices-v1.0.bin"))
        self.voice, self.speed = voice, speed
        self._queue: queue.Queue[tuple[int, str]] = queue.Queue()
        self._generation = 0  # goes up on stop(), so older speech is dropped
        threading.Thread(target=self._work, daemon=True).start()

    def synthesise(self, text: str):
        lang = "en-gb" if self.voice.startswith("b") else "en-us"
        return self._kokoro.create(text, voice=self.voice, speed=self.speed, lang=lang)

    @property
    def busy(self) -> bool:
        return self._queue.unfinished_tasks > 0

    def say(self, text: str) -> None:
        self._queue.put((self._generation, text))

    def stop(self) -> None:
        self._generation += 1
        self._sd.stop()

    def _work(self) -> None:
        while True:
            generation, text = self._queue.get()
            try:
                if generation != self._generation:
                    continue
                samples, rate = self.synthesise(text)
                if generation == self._generation:
                    self._sd.play(samples, rate)
                    self._sd.wait()
            except Exception as exc:  # speech failing must not stop the assistant
                print(f"(couldn't speak: {exc})")
            finally:
                self._queue.task_done()


class Listener:
    def __init__(self, whisper_model: str, key: str | None = None):
        """`key` is the key to hold. Leave it out if something else starts and stops recording."""
        import numpy
        import sounddevice

        if key is not None:
            if key.casefold() not in KEYS:
                raise ValueError(f"talk_key must be one of: {', '.join(KEYS)}")
            if sys.platform != "win32":
                raise RuntimeError("Push-to-talk only works on Windows")
            self._vk = KEYS[key.casefold()]
        self._np, self._sd = numpy, sounddevice
        self._whisper = load_whisper(whisper_model, offline=True)
        self._whisper_lock = threading.Lock()
        self.hearing = False  # someone is part-way through a phrase
        self.keep_long_phrases = False  # for dictation
        self.level = 0.0  # how loud the microphone is right now, from 0 to 1

    def _measure(self, sound: Any) -> Any:
        loudness = float(self._np.sqrt(self._np.mean(sound**2)))  # speech is usually 0.01 to 0.2
        self.level = round(min(1.0, (loudness * 6) ** 0.5), 2)
        return sound

    def _held(self) -> bool:
        # Asks Windows about this one key. Nothing else you type is seen.
        return bool(ctypes.windll.user32.GetAsyncKeyState(self._vk) & 0x8000)

    def record(self, on_start) -> Any:
        """Wait for the key, record until it is released, return the audio (or None)."""
        while not self._held():
            time.sleep(0.02)
        on_start()
        audio = self.record_while(self._held)
        while self._held():  # after the time limit, wait for the key to come up
            time.sleep(0.02)
        return audio

    def record_while(self, keep_going: Callable[[], bool]) -> Any:
        """Record for as long as keep_going() is true, up to the limit."""
        chunks: list[Any] = []
        started = time.monotonic()
        with self._sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            callback=lambda data, *_: chunks.append(self._measure(data.copy())),
        ):
            while keep_going() and time.monotonic() - started < MAX_RECORD_SECONDS:
                time.sleep(0.02)
        if not chunks or time.monotonic() - started < MIN_RECORD_SECONDS:
            return None
        return self._np.concatenate(chunks).reshape(-1)

    def phrases(self, keep_going: Callable[[], bool], ignore: Callable[[], bool]) -> Iterator[Any]:
        """Keep the microphone open and give each phrase as it ends, or None several
        times a second while there isn't one. Sound is dropped while ignore() is true."""
        from faster_whisper.vad import get_vad_model

        detector = get_vad_model()
        cutter = PhraseCutter(
            lambda sound: bool((detector(sound)[-CHECK_BLOCKS:] > 0.5).any()), lambda: self.keep_long_phrases
        )
        blocks: queue.Queue[Any] = queue.Queue()
        try:
            with self._sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="float32",
                blocksize=BLOCK,
                callback=lambda data, *_: blocks.put(self._measure(data.reshape(-1).copy())),
            ):
                while keep_going():
                    try:
                        block = blocks.get(timeout=3)
                    except queue.Empty:
                        raise RuntimeError("no sound is coming from it") from None
                    if ignore():
                        cutter.reset()
                        phrase = None
                    else:
                        phrase = cutter.feed(block)
                    self.hearing = cutter.hearing
                    yield phrase
        finally:
            self.hearing = False

    def transcribe(self, audio: Any, expect: str | None = None) -> str:
        """`expect` is an unusual word that is likely to be said."""
        with self._whisper_lock:
            segments, _ = self._whisper.transcribe(
                audio,
                language="en",
                beam_size=3,
                vad_filter=True,
                condition_on_previous_text=False,
                hotwords=expect,
            )
            return " ".join(s.text.strip() for s in segments).strip()
