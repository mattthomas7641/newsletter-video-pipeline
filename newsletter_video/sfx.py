"""Frame-synced UI sound effects for the rendered shorts: a pop when the
badge and each callout card land, a soft chime when a highlight sweeps in.

The sounds are synthesized here (numpy), so there is no audio kit to ship or
license. Cue times come from the same payload the composition renders, so the
effects land on the visual events. The stem is mixed into the finished mp4
under the narration and the result is normalized to about -15 LUFS, which
keeps the effects from overpowering the voice.
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import numpy as np
import soundfile

SAMPLE_RATE = 44100
SFX_ENABLED_ENV = "SFX_ENABLED"  # SFX_ENABLED=0 turns the effects off
SFX_GAIN = 0.35  # effects level relative to the narration in the mix
TARGET_LUFS = -15.0
BADGE_AT = 0.15  # the topic badge enters at the start of the short

log = logging.getLogger("newsletter_video")


def enabled() -> bool:
    import os

    return os.environ.get(SFX_ENABLED_ENV, "1").strip().lower() not in ("0", "false", "no", "off")


def _pop() -> np.ndarray:
    t = np.arange(int(0.14 * SAMPLE_RATE)) / SAMPLE_RATE
    freq = 520 * np.exp(-t * 14) + 180  # quick downward pitch sweep
    wave = np.sin(2 * np.pi * np.cumsum(freq) / SAMPLE_RATE)
    return wave * np.exp(-t * 28) * 0.8


def _chime() -> np.ndarray:
    t = np.arange(int(0.45 * SAMPLE_RATE)) / SAMPLE_RATE
    wave = np.sin(2 * np.pi * 1318.5 * t) + 0.4 * np.sin(2 * np.pi * 1975.5 * t)
    return wave * np.exp(-t * 9) * 0.35


def cue_times(payload: dict) -> list[tuple[float, str]]:
    """(seconds, kind) for each visual event in a story payload."""
    cues = [(BADGE_AT, "pop")]
    for card in payload["cards"]:
        cues.append((card["start"], "pop"))
        cues.append((card["highlightAt"], "chime"))
    return sorted(cues)


def write_stem(payload: dict, dst: Path) -> None:
    sounds = {"pop": _pop(), "chime": _chime()}
    out = np.zeros(int((payload["duration"] + 1.0) * SAMPLE_RATE), dtype=np.float32)
    for at, kind in cue_times(payload):
        start = int(at * SAMPLE_RATE)
        sound = sounds[kind][: max(len(out) - start, 0)]
        out[start:start + len(sound)] += sound
    soundfile.write(str(dst), np.clip(out, -1.0, 1.0), SAMPLE_RATE)


def mix_into(video: Path, payload: dict, ffmpeg_exe: str, work_dir: Path) -> None:
    """Replaces `video` with a copy whose audio is narration + effects. On
    any failure the original video is left untouched."""
    stem = work_dir / "sfx.wav"
    mixed = video.with_name(f".sfx-{video.name}")
    try:
        write_stem(payload, stem)
        subprocess.run(
            [ffmpeg_exe, "-y", "-loglevel", "error", "-i", str(video), "-i", str(stem),
             "-filter_complex",
             f"[1:a]volume={SFX_GAIN}[fx];"
             f"[0:a][fx]amix=inputs=2:duration=first:normalize=0,"
             f"loudnorm=I={TARGET_LUFS}:TP=-1.5:LRA=11[a]",
             "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", str(mixed)],
            check=True, timeout=300,
        )
        mixed.replace(video)
    except (subprocess.SubprocessError, OSError, RuntimeError) as exc:
        log.warning("Sound effects skipped for %s: %s", video.name, type(exc).__name__)
        mixed.unlink(missing_ok=True)
