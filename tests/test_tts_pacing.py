"""Even pacing for the Kokoro narrator: sentences voiced one at a time, rushed ones re-voiced slower, and a
fixed pause between them (longer after a question). The model is a stand-in; no audio model is loaded."""
from __future__ import annotations

import numpy as np
import pytest
import soundfile

from newsletter_video import tts

RATE = 24000


class FakeKokoro:
    """Speaks every letter for `seconds_per_sound / speed` seconds; short texts can be made to come out rushed."""

    def __init__(self, rushed_below: int = 0, tokenizer: bool = True):
        self.calls: list[tuple[str, float]] = []
        self.rushed_below = rushed_below
        if tokenizer:
            self.tokenizer = self

    def phonemize(self, text, lang):
        return "".join(c for c in text.lower() if c.isalpha())

    def create(self, value, voice, speed, lang):
        self.calls.append((value, round(speed, 3)))
        sounds = len(self.phonemize(value, lang))
        pace = tts.KOKORO_PACE * speed * (1.25 if sounds < self.rushed_below else 1.0)
        return np.full(int(RATE * sounds / pace), 0.5, dtype="float32"), RATE


@pytest.fixture
def voice(monkeypatch, tmp_path):
    def use(model):
        monkeypatch.setattr(tts, "_kokoro_model", model)
        return model

    monkeypatch.delenv("KOKORO_EVEN_PACE", raising=False)
    return use


def _longest_silence(path) -> float:
    samples, rate = soundfile.read(str(path), dtype="float32")
    quiet, longest = 0, 0
    for loud in np.abs(samples) > 0.01:
        quiet = 0 if loud else quiet + 1
        longest = max(longest, quiet)
    return longest / rate


@pytest.mark.parametrize("text, expected", [
    ("What did they buy? Mostly retail.", ["What did they buy?", "Mostly retail."]),
    ("The U.S. approved it. Nvidia Corp. said no.", ["The U.S. approved it.", "Nvidia Corp. said no."]),
    ("It costs $4.50 per task vs. $10 on Opus. That's less than half.",
     ["It costs $4.50 per task vs. $10 on Opus.", "That's less than half."]),
    ("Nvidia said no. Why? Because of chips.", ["Nvidia said no. Why?", "Because of chips."]),  # one word stays put
    ("Version 2.5 ships today.", ["Version 2.5 ships today."]),
    ("no full stop at all", ["no full stop at all"]),
])
def test_split_sentences(text, expected):
    assert tts.split_sentences(text) == expected


def test_a_question_and_its_answer_are_voiced_apart_with_a_pause(voice, tmp_path):
    model = voice(FakeKokoro())
    out = tmp_path / "line.wav"
    tts._kokoro_in_process("What did they buy? Mostly retail.", out, "am_puck", 1.1)
    assert [c[0] for c in model.calls] == ["What did they buy?", "Mostly retail."]
    assert _longest_silence(out) == pytest.approx(tts.QUESTION_PAUSE, abs=0.01)


def test_plain_sentences_get_the_shorter_pause(voice, tmp_path):
    voice(FakeKokoro())
    out = tmp_path / "line.wav"
    tts._kokoro_in_process("Retail took the biggest share. Orders ran up to ten thousand dollars.", out, "am_puck", 1.1)
    assert _longest_silence(out) == pytest.approx(tts.SENTENCE_PAUSE, abs=0.01)


def test_a_rushed_sentence_is_voiced_again_slower_and_a_normal_one_is_not(voice, tmp_path):
    model = voice(FakeKokoro(rushed_below=20))  # the stand-in rushes anything under 20 sounds by 25%
    tts._kokoro_in_process("It was big. This much longer sentence comes out at the ordinary pace every time.",
                           tmp_path / "line.wav", "am_puck", 1.1)
    short = [c for c in model.calls if c[0] == "It was big."]
    long_ = [c for c in model.calls if c[0].startswith("This much")]
    assert len(short) == 2 and short[0][1] == 1.1 and 0.88 <= short[1][1] < 1.1  # re-voiced, slower, within the floor
    assert len(long_) == 1  # left alone


def test_a_slow_sentence_is_never_sped_up(voice, tmp_path, monkeypatch):
    model = voice(FakeKokoro())
    monkeypatch.setattr(tts, "KOKORO_PACE", tts.KOKORO_PACE * 1.4)  # everything now reads as slower than the target
    tts._kokoro_in_process("Ninety-nine times what it was on September first.", tmp_path / "line.wav", "am_puck", 1.1)
    assert len(model.calls) == 1


def test_switch_off_voices_the_line_in_one_piece(voice, tmp_path, monkeypatch):
    model = voice(FakeKokoro(rushed_below=99))
    monkeypatch.setenv("KOKORO_EVEN_PACE", "0")
    tts._kokoro_in_process("What did they buy? Mostly retail.", tmp_path / "line.wav", "am_puck", 1.1)
    assert model.calls == [("What did they buy? Mostly retail.", 1.1)]


def test_a_model_that_cannot_count_sounds_still_speaks(voice, tmp_path):
    model = voice(FakeKokoro(rushed_below=99, tokenizer=False))
    out = tmp_path / "line.wav"
    tts._kokoro_in_process("It was big. Very big indeed.", out, "am_puck", 1.1)
    assert len(model.calls) == 2 and out.stat().st_size > 1000  # no pacing without a sound count, and no failure
