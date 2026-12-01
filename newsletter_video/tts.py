"""Text-to-speech backend, pluggable via the TTS_PROVIDER env var.

Default: Kokoro-82M via the HyperFrames CLI (TTS_PROVIDER=kokoro) — a
natural-sounding neural voice that runs locally, free, no API key. Needs
`kokoro-onnx` + `soundfile` in the venv; the voice data (~27 MB) downloads
once on first use. Pick a voice with KOKORO_VOICE (`npx hyperframes tts
--list`) and pace with KOKORO_SPEED.

VOICE_EFFECT=cartoon (off by default) pitches whatever voice comes out up into
a squeaky, nasal cartoon register without changing its pace; CARTOON_PITCH
sets how far (1.0 = off). VOICE_EFFECT=none (default) keeps the natural voice.

Fallback: macOS's built-in `say` command (TTS_PROVIDER=say) — robotic, but
always available on this machine.

Optional: ElevenLabs (TTS_PROVIDER=elevenlabs), for a custom/cloned voice —
e.g. a Peter-Griffin-style voice you've added to your own ElevenLabs Voice
Library. Requires ELEVENLABS_API_KEY and VOICE_ID in your .env. This script
does not source, scrape, or download any third-party voice model for you —
bring your own account and voice.

Voicebox (TTS_PROVIDER=voicebox) — a cloned voice via the local Voicebox app
(voicebox.sh, MIT-licensed, runs entirely on this machine). Requires the
Voicebox app running (its API listens on localhost:17493) and
VOICEBOX_PROFILE_ID set to a voice profile you've already cloned there from
your own reference audio — this script doesn't source or clone the
reference voice for you.
"""
from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import imageio_ffmpeg
import numpy as np

log = logging.getLogger(__name__)

DEFAULT_SAY_VOICE = "Samantha"  # any voice from `say -v ?`
DEFAULT_KOKORO_VOICE = "af_heart"
DEFAULT_KOKORO_SPEED = "1.1"  # a touch quicker reads better for shorts
# Pinned to match hf_template/package.json so renders stay reproducible.
HYPERFRAMES_VERSION = "0.8.141"

# Use the ffmpeg binary bundled with imageio-ffmpeg (a pip dependency of
# moviepy) instead of relying on a system-wide ffmpeg on PATH.
_FFMPEG_EXE = imageio_ffmpeg.get_ffmpeg_exe()


def _say_backend(text: str, out_path: Path) -> Path:
    aiff_path = out_path.with_suffix(".aiff")
    voice = os.environ.get("SAY_VOICE", DEFAULT_SAY_VOICE)
    subprocess.run(
        ["say", "-v", voice, "-o", str(aiff_path), text],
        check=True,
    )
    subprocess.run(
        [_FFMPEG_EXE, "-y", "-loglevel", "error", "-i", str(aiff_path), str(out_path)],
        check=True,
    )
    aiff_path.unlink(missing_ok=True)
    return out_path


def npx_path() -> str:
    """launchd runs with a bare PATH, so fall back to an nvm-installed node."""
    found = os.environ.get("HYPERFRAMES_NPX") or shutil.which("npx")
    if found:
        return found
    nvm = sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/npx")))
    if nvm:
        return nvm[-1]
    raise FileNotFoundError("npx not found — install Node.js or set HYPERFRAMES_NPX")


def hyperframes_env(npx: str) -> dict:
    """HyperFrames shells out to ffmpeg/ffprobe, node and (for TTS) a Python
    with kokoro-onnx; this venv (a conda env) provides all but node."""
    venv_bin = str(Path(sys.executable).parent)
    path = os.pathsep.join([venv_bin, str(Path(npx).parent), os.environ.get("PATH", "")])
    return {**os.environ, "PATH": path, "HYPERFRAMES_PYTHON": sys.executable}


# Kokoro model files, downloaded once by `hyperframes tts` (or its first use).
KOKORO_DIR = Path.home() / ".cache" / "hyperframes" / "tts"
KOKORO_MODEL = KOKORO_DIR / "models" / "kokoro-v1.0.onnx"
KOKORO_VOICES = KOKORO_DIR / "voices" / "voices-v1.0.bin"
_kokoro_model = None


# Even pacing. Kokoro speaks a short line about 20% faster than a long one at the same speed setting, and puts
# almost no pause (0.03s measured) between two sentences voiced together, so a question ran straight into its
# answer (2026-11-30: "What did they buy? Mostly retail."). So each sentence is voiced on its own, re-voiced
# slower when it came out rushed, and joined with a fixed pause. KOKORO_EVEN_PACE=0 turns it off.
KOKORO_PACE = 13.6  # speech sounds per second at speed 1.0: the median of long lines (12.2 to 14.7 measured)
PACE_LIMIT = 1.10  # a sentence faster than this share of the target is re-voiced slower; slow ones are left alone
# (a line full of numbers is slow because its words are long, and speeding it up would only make it harder to follow)
SENTENCE_PAUSE = 0.30  # seconds of silence between sentences of one line
QUESTION_PAUSE = 0.45  # ...and after a question, so the answer lands
_ABBREVIATION = re.compile(r"(?:\b(?:[A-Za-z]\.){2,}|\b(?:Mr|Mrs|Ms|Dr|Inc|Corp|Co|Ltd|vs|St|No|Jr|Sr|Gen|Sen|Rep|Gov|Prof)\.)$")


def even_pace_enabled() -> bool:
    return os.environ.get("KOKORO_EVEN_PACE", "1").strip().lower() not in ("0", "off", "false", "no")


def split_sentences(text: str) -> list[str]:
    """The sentences of a spoken line. A full stop inside an abbreviation or initials ("U.S.", "Inc.") or before
    a lower-case word does not end one, and a one-word sentence stays with its neighbour."""
    parts, start = [], 0
    for m in re.finditer(r"[.!?][\"')\]]?\s+(?=[A-Z0-9\"'(\[$])", text):
        piece = text[start:m.end()].strip()
        if _ABBREVIATION.search(piece.rstrip("\"')]")):
            continue
        parts.append(piece)
        start = m.end()
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    merged: list[str] = []
    for piece in parts:
        if merged and (len(piece.split()) < 2 or len(merged[-1].split()) < 2):
            merged[-1] = f"{merged[-1]} {piece}"
        else:
            merged.append(piece)
    return merged or [text]


def _voiced_seconds(samples) -> float:
    loud = np.flatnonzero(np.abs(samples) > 0.02 * (float(np.abs(samples).max()) or 1.0))
    return float(loud[-1] - loud[0]) if len(loud) else 0.0


def _kokoro_in_process(text: str, out_path: Path, voice: str, speed: float) -> None:
    """Same synthesis as `hyperframes tts`, but the model is loaded once per
    run instead of once per line (saves ~6s of startup per spoken line), each sentence is voiced on its own at
    an even pace, and sentences are joined with a fixed pause (see KOKORO_PACE)."""
    global _kokoro_model
    import soundfile
    from kokoro_onnx import Kokoro

    if _kokoro_model is None:
        _kokoro_model = Kokoro(str(KOKORO_MODEL), str(KOKORO_VOICES))
    lang = "en-gb" if voice.startswith("b") else "en-us"

    def create(value: str, at_speed: float):
        try:
            return _kokoro_model.create(value, voice=voice, speed=at_speed, lang=lang)
        except IndexError:  # line too long for one pass: split at the space nearest the middle
            if len(value) < 2:
                raise
            spaces = [i for i, c in enumerate(value) if c.isspace()] or [len(value) // 2]
            mid = min(spaces, key=lambda i: abs(i - len(value) // 2))
            (left, rate), (right, _) = create(value[:mid], at_speed), create(value[mid:], at_speed)
            return np.concatenate([left, right]), rate

    def sounds_in(value: str) -> int:
        """How many speech sounds the sentence has (0 when the model cannot say, e.g. a test stand-in)."""
        try:
            phonemes = _kokoro_model.tokenizer.phonemize(value, lang)
        except Exception:  # noqa: BLE001 - pacing is a refinement; never fail the voice over it
            return 0
        return sum(1 for c in phonemes if (c.isalpha() or ord(c) > 200) and c not in "ˈˌː")

    def evenly(value: str):
        samples, rate = create(value, speed)
        sounds, seconds = sounds_in(value), _voiced_seconds(samples) / rate
        if sounds < 6 or seconds <= 0:
            return samples, rate
        target = KOKORO_PACE * speed
        pace = sounds / seconds
        if pace <= PACE_LIMIT * target:
            return samples, rate
        adjusted = max(speed * 0.8, speed * target * 1.03 / pace)
        log.info("Kokoro: %r came out rushed (%.1f sounds/s, target %.1f): re-voiced at speed %.2f", value[:40],
                 pace, target, adjusted)
        return create(value, adjusted)

    if not even_pace_enabled():
        samples, rate = create(text, speed)
        soundfile.write(str(out_path), samples, rate)
        return
    pieces, rate = [], None
    sentences = split_sentences(text)
    for k, sentence in enumerate(sentences):
        samples, rate = evenly(sentence)
        pieces.append(samples)
        if k + 1 < len(sentences):
            pause = QUESTION_PAUSE if sentence.rstrip("\"')]").endswith("?") else SENTENCE_PAUSE
            pieces.append(np.zeros(int(pause * rate), dtype=samples.dtype))
    soundfile.write(str(out_path), np.concatenate(pieces), rate)


def _kokoro_backend(text: str, out_path: Path, speed: float | None = None, voice: str | None = None) -> Path:
    voice = voice or os.environ.get("KOKORO_VOICE", DEFAULT_KOKORO_VOICE)
    speed = float(speed or os.environ.get("KOKORO_SPEED", DEFAULT_KOKORO_SPEED))
    if KOKORO_MODEL.exists() and KOKORO_VOICES.exists():
        _kokoro_in_process(text, out_path, voice, speed)
        return out_path
    # First run on a new machine: let the HyperFrames CLI download the model.
    npx = npx_path()
    subprocess.run(
        [npx, "--yes", f"hyperframes@{HYPERFRAMES_VERSION}", "tts", text,
         "--voice", voice, "--speed", str(speed), "--output", str(out_path), "--json"],
        check=True,
        stdout=subprocess.DEVNULL,
        env=hyperframes_env(npx),
    )
    return out_path


VOICEBOX_BASE_URL = "http://localhost:17493"
DEFAULT_VOICEBOX_ENGINE = "qwen"
DEFAULT_VOICEBOX_MODEL_SIZE = "0.6B"
DEFAULT_VOICEBOX_INSTRUCT = ""  # natural delivery by default — "more emphasis" instructions
# pushed Qwen3-TTS into exaggerated delivery that distorted sibilants into a lisp.
VOICEBOX_TIMEOUT_SECONDS = 120  # per socket read on the status stream
VOICEBOX_STARTUP_TIMEOUT_SECONDS = 90
# Wall-clock cap on one generation. Observed failure: Voicebox wedges with
# the generation stuck at "generating" forever while its /tasks/active is
# empty and /health still answers — the SSE stream keeps sending
# heartbeats, so a per-read timeout alone never fires. A whole 110-word
# clip normally takes well under two minutes.
DEFAULT_VOICEBOX_GENERATION_TIMEOUT_SECONDS = 420
MIN_AUDIO_SECONDS = 1.0  # anything shorter is a broken clip, not narration


class VoiceboxWedged(RuntimeError):
    """Voicebox accepted the job but never finished it; quit + relaunch fixes it."""


def _voicebox_generation_timeout() -> float:
    return float(os.environ.get("VOICEBOX_GENERATION_TIMEOUT", DEFAULT_VOICEBOX_GENERATION_TIMEOUT_SECONDS))


def _voicebox_is_up() -> bool:
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(f"{VOICEBOX_BASE_URL}/health", timeout=5):
            return True
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _ensure_voicebox_running() -> None:
    """The daily run is unattended (launchd at 7am) and Voicebox is a
    regular desktop app, not a daemon — its server can also die between
    runs (observed once: the backend process exited while the app shell
    stayed up). Launch/relaunch it and wait for the API before generating."""
    import subprocess
    import time

    from .supervisor import FatalPipelineError

    if _voicebox_is_up():
        return
    try:
        subprocess.run(["open", "-a", "Voicebox"], check=True, timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        raise FatalPipelineError("Voicebox app could not be launched (is it installed?) — "
                                 "install it or change TTS_PROVIDER") from exc
    deadline = time.monotonic() + VOICEBOX_STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _voicebox_is_up():
            return
        time.sleep(3)
    raise FatalPipelineError(
        f"Voicebox didn't come up within {VOICEBOX_STARTUP_TIMEOUT_SECONDS}s of launching it."
    )


VOICEBOX_SERVER_PATH = "/Applications/Voicebox.app/Contents/MacOS/voicebox-server"


def _kill_voicebox_server() -> None:
    """Quitting the Voicebox app does NOT stop its voicebox-server process:
    the server keeps running (for weeks, in practice) with whatever stuck
    generations it has queued, so a plain quit-and-reopen "restart" silently
    restarts nothing. Stop the server itself."""
    import subprocess
    import time

    for sig in ("-TERM", "-KILL"):
        subprocess.run(["pkill", sig, "-f", VOICEBOX_SERVER_PATH], check=False, timeout=15)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and _voicebox_is_up():
            time.sleep(1)
        if not _voicebox_is_up():
            return


def _restart_voicebox() -> None:
    """Quit the app and stop its server (its /health keeps answering even
    when generation is wedged, so a health check can't tell), then relaunch
    and wait for it."""
    import subprocess

    subprocess.run(["osascript", "-e", 'tell application "Voicebox" to quit'], check=False, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _kill_voicebox_server()
    _ensure_voicebox_running()


def _voicebox_wait_for_generation(gen_id: str, already_done: str | None) -> None:
    """/generate/{id}/status is a long-lived SSE stream, not a snapshot to
    repoll — read it as one connection and consume lines as they arrive.
    Bounded by a wall-clock deadline as well as the per-read timeout:
    heartbeats alone must not keep this alive forever."""
    import json
    import time
    import urllib.request

    if already_done == "completed":
        return
    if already_done == "failed":
        raise RuntimeError("Voicebox generation failed")

    deadline = time.monotonic() + _voicebox_generation_timeout()
    url = f"{VOICEBOX_BASE_URL}/generate/{gen_id}/status"
    try:
        with urllib.request.urlopen(url, timeout=VOICEBOX_TIMEOUT_SECONDS) as resp:
            for raw_line in resp:
                if time.monotonic() > deadline:
                    break
                line = raw_line.decode().strip()
                if not line.startswith("data:"):
                    continue
                payload = json.loads(line[len("data:") :].strip())
                status = payload.get("status")
                if status == "failed":
                    raise RuntimeError(f"Voicebox generation failed: {payload.get('error')}")
                if status == "completed":
                    return
    except TimeoutError as exc:  # no bytes at all for VOICEBOX_TIMEOUT_SECONDS
        raise VoiceboxWedged(f"Voicebox status stream went silent for {VOICEBOX_TIMEOUT_SECONDS}s") from exc
    if time.monotonic() > deadline:
        raise VoiceboxWedged(
            f"Voicebox generation {gen_id} still not finished after {_voicebox_generation_timeout():.0f}s"
        )
    raise RuntimeError("Voicebox status stream ended without a terminal status")


def _voicebox_backend(text: str, out_path: Path, speed: float | None = None) -> Path:
    """One generation; if Voicebox wedges mid-way, it's quit, relaunched
    and the clip is tried once more before giving up on this video."""
    try:
        return _voicebox_generate(text, out_path, speed)
    except VoiceboxWedged as exc:
        import logging

        logging.getLogger("newsletter_video").warning("%s — restarting Voicebox and retrying once", exc)
        _restart_voicebox()
        return _voicebox_generate(text, out_path, speed)


def _voicebox_generate(text: str, out_path: Path, speed: float | None = None) -> Path:
    import json
    import urllib.error
    import urllib.request

    from .characters import active

    _ensure_voicebox_running()
    character = active()  # the selected character's voice settings win over the .env defaults
    profile_id = (character.voicebox_profile_id if character else None) or os.environ["VOICEBOX_PROFILE_ID"]
    engine = (character.engine if character else None) or os.environ.get("VOICEBOX_ENGINE", DEFAULT_VOICEBOX_ENGINE)
    model_size = ((character.model_size if character else None)
                  or os.environ.get("VOICEBOX_MODEL_SIZE", DEFAULT_VOICEBOX_MODEL_SIZE))
    instruct = ((character.instruct if character else None)
                or os.environ.get("VOICEBOX_INSTRUCT", DEFAULT_VOICEBOX_INSTRUCT))

    request_body = {"profile_id": profile_id, "text": text, "engine": engine, "model_size": model_size}
    if instruct:
        request_body["instruct"] = instruct
    payload = json.dumps(request_body).encode()
    req = urllib.request.Request(
        f"{VOICEBOX_BASE_URL}/generate", data=payload,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            gen = json.load(resp)
    except urllib.error.URLError as exc:
        raise RuntimeError(
            "Couldn't reach Voicebox at localhost:17493 — is the Voicebox app running?"
        ) from exc
    gen_id = gen["id"]
    _voicebox_wait_for_generation(gen_id, gen.get("status"))

    with urllib.request.urlopen(f"{VOICEBOX_BASE_URL}/audio/{gen_id}", timeout=VOICEBOX_TIMEOUT_SECONDS) as resp:
        out_path.write_bytes(resp.read())
    try:
        check_audio(out_path, text)
    except RuntimeError as exc:  # a broken clip is treated like a wedge: restart, retry once
        raise VoiceboxWedged(str(exc)) from exc

    if speed and speed != 1.0:
        _apply_speed(out_path, speed)
    return out_path


def _apply_speed(path: Path, speed: float) -> None:
    """Time-stretches audio by `speed` in place (atempo supports 0.5-2.0,
    comfortably covering this project's MIN_SPEED..MAX_SPEED range)."""
    tmp = path.with_name(f"{path.stem}.spd{path.suffix}")
    subprocess.run(
        [_FFMPEG_EXE, "-y", "-loglevel", "error", "-i", str(path), "-af", f"atempo={speed:.4f}", str(tmp)],
        check=True,
    )
    tmp.replace(path)


def _elevenlabs_backend(text: str, out_path: Path) -> Path:
    api_key = os.environ["ELEVENLABS_API_KEY"]
    voice_id = os.environ["VOICE_ID"]
    from elevenlabs.client import ElevenLabs

    client = ElevenLabs(api_key=api_key)
    audio = client.text_to_speech.convert(
        voice_id=voice_id,
        text=text,
        model_id=os.environ.get("ELEVENLABS_MODEL_ID", "eleven_multilingual_v2"),
    )
    with open(out_path, "wb") as f:
        for chunk in audio:
            f.write(chunk)
    return out_path


DEFAULT_VOICE_EFFECT = "none"
DEFAULT_CARTOON_PITCH = "1.45"


def _cartoon_effect(path: Path) -> None:
    """Raises pitch by CARTOON_PITCH while keeping duration (resample up,
    then time-stretch back), plus a mid/upper-mid boost for a nasal tone."""
    import soundfile

    pitch = float(os.environ.get("CARTOON_PITCH", DEFAULT_CARTOON_PITCH))
    if pitch == 1.0:
        return
    rate = soundfile.info(str(path)).samplerate
    filters = ",".join([
        f"asetrate={rate}*{pitch}",
        f"aresample={rate}",
        f"atempo={1 / pitch:.4f}",
        "highpass=f=180",
        "equalizer=f=1400:t=o:w=1.2:g=5",
        "equalizer=f=3200:t=o:w=1:g=3",
        "alimiter=limit=0.9",
    ])
    tmp = path.with_name(f"{path.stem}.fx{path.suffix}")
    subprocess.run(
        [_FFMPEG_EXE, "-y", "-loglevel", "error", "-i", str(path), "-af", filters, str(tmp)],
        check=True,
    )
    tmp.replace(path)


# The audio-only pronunciation layer (respellings, money, years, acronyms...) lives in pronounce.py;
# re-exported here because callers import it from tts.
from .pronounce import PRONUNCIATIONS, speakable, spoken_words  # noqa: E402,F401


def base_speed() -> float:
    return float(os.environ.get("KOKORO_SPEED", DEFAULT_KOKORO_SPEED))


def synthesize(text: str, out_path: Path, speed: float | None = None) -> Path:
    """Renders `text` to a WAV/MP3 file at `out_path` and returns it.
    `speed` overrides KOKORO_SPEED (Kokoro only)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    text = speakable(text)
    from .characters import active

    character = active()
    kokoro_voice = None
    if character and character.tts == "kokoro":
        provider, kokoro_voice = "kokoro", character.kokoro_voice  # a character with a built-in voice always uses it
    elif character and character.voicebox_profile_id:
        provider = "voicebox"  # a character with its own cloned voice always uses it
    else:
        provider = os.environ.get("TTS_PROVIDER", "kokoro")
    if provider == "voicebox":
        _voicebox_backend(text, out_path, speed)
    elif provider == "elevenlabs":
        _elevenlabs_backend(text, out_path)
    elif provider == "say":
        _say_backend(text, out_path)
    else:
        _kokoro_backend(text, out_path, speed, kokoro_voice)
    if os.environ.get("VOICE_EFFECT", DEFAULT_VOICE_EFFECT) == "cartoon":
        _cartoon_effect(out_path)
    check_audio(out_path, text)
    return out_path


def audio_duration_seconds(path: Path) -> float:
    from moviepy import AudioFileClip

    with AudioFileClip(str(path)) as clip:
        return clip.duration


# Slowest plausible narration; a clip shorter than words / this is truncated.
MAX_WORDS_PER_SECOND = 6.0


def check_audio(path: Path, text: str) -> None:
    """Rejects a TTS clip that is empty, silent or far too short for its
    text — a wedged or crashing backend has returned such files, and a
    silent 40-second video would otherwise be rendered and uploaded."""
    import soundfile

    try:
        info = soundfile.info(str(path))
        samples, _ = soundfile.read(str(path), dtype="float32", always_2d=True)
    except Exception as exc:
        raise RuntimeError(f"TTS wrote an unreadable audio file ({exc})") from exc
    duration = info.frames / info.samplerate if info.samplerate else 0.0
    words = len(text.split())
    if duration < MIN_AUDIO_SECONDS or duration < words / MAX_WORDS_PER_SECOND:
        raise RuntimeError(f"TTS clip is {duration:.1f}s for {words} words — truncated")
    if not len(samples) or float(np.abs(samples).max()) < 0.01:
        raise RuntimeError("TTS clip is silent")


if __name__ == "__main__":
    out = synthesize("Yo, this is a test of the brainrot news voice.", Path("/tmp/tldr_tts_test.wav"))
    print(f"Wrote {out}, duration={audio_duration_seconds(out):.2f}s")
