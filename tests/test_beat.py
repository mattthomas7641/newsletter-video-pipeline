"""The deep dive ("beat" format): the Haiku writer's checks and fix rounds, story choice, the plan-to-payload step,
saved plans and the style dispatch. Every Claude call is a stub."""
from __future__ import annotations

import pytest

from newsletter_video import beat_builder, beat_writer, factcheck, must_cover
from newsletter_video.script_writer import Story


def story(title="Intel faced a choice", summary="The U.S. got 10% of Intel. A lawyer said it was not a negotiation.",
          url="https://arstechnica.com/x"):
    return Story(edition="tech", section="News", title=title, summary=summary, url=url)


def chapter(say, visual="checklist", items=None, **kw):
    ch = {"label": "the news", "say": say, "emphasis": [], "visual": visual,
          "items": items or [{"label": "A point", "value": "", "detail": "", "cue": ""}],
          "quote": "", "quote_by": "", "prop": "none", "prop_text": "", "prop_cue": ""}
    ch.update(kw)
    return ch


def good_spec(words_per_chapter=28, n=5):
    line = " ".join(["word"] * (words_per_chapter - 4)) + " the government got ten"
    chs = [chapter([line]) for _ in range(n)]
    chs[0] = chapter(["The U.S. got ten percent of Intel for nothing, documents show."] + [line], emphasis=["Intel"],
                     visual="share", items=[{"label": "of Intel", "value": "10%", "detail": "", "cue": "percent"}],
                     prop="big", prop_text="10%", prop_cue="ten")
    return {"title": "How the U.S. got 10% of Intel", "post_caption": "A lawsuit shows how.", "hashtags": ["#Intel", "ai news"],
            "chapters": chs, "ending_question": "Where should the line be?"}


# --- the writer's own checks ---------------------------------------------------------------------------------------

def test_a_good_plan_passes_and_bad_ones_say_why():
    assert beat_writer.validate(good_spec()) == []
    short = good_spec(words_per_chapter=8)
    assert any("spoken words" in e for e in beat_writer.validate(short))
    no_q = good_spec(); no_q["ending_question"] = "Tell me below."
    assert "the ending is not a question" in beat_writer.validate(no_q)
    assert beat_writer.validate({"chapters": []})[0].startswith("0 chapters")
    assert beat_writer.validate(None) == ["no chapters"]


def test_the_plan_becomes_a_script_the_pipeline_knows():
    sc = beat_writer.to_script(good_spec(), [story()])
    assert sc.hook.startswith("The U.S. got ten percent") and len(sc.beats) == 4
    assert sc.outro == "Where should the line be? Let me know in the comments below."
    assert sc.hashtags == ["Intel", "ainews"] and sc.writer == "claude"
    assert beat_writer.is_beat_plan(sc.beat_plan) and beat_writer.spec_for(sc) is sc.beat_plan["spec"]


# --- writing, checking, rewriting -----------------------------------------------------------------------------------

@pytest.fixture
def claude(monkeypatch):
    """Scripted answers per call kind: writer / rewrite / safe version / check."""
    calls, answers = [], {}

    def fake(model, system, user, schema, what):
        calls.append((what, model))
        seq = answers.get(what) or answers.get("writer" if what in ("rewrite", "safe version") else what)
        return seq.pop(0) if isinstance(seq, list) and seq else (seq if not isinstance(seq, list) else None)

    monkeypatch.setattr(beat_writer, "_claude", fake)
    monkeypatch.setattr(beat_writer, "material", lambda stories: "SUMMARY: " + stories[0].summary)
    monkeypatch.setenv("BEAT_CHECK", "1")
    return calls, answers


def test_a_clean_script_is_written_once_and_checked_once(claude):
    calls, answers = claude
    answers["writer"] = [good_spec()]
    answers["check"] = [{"problems": [{"claim": "wording could be tighter", "severity": "minor"}]}]  # minor never blocks
    sc = beat_writer.write_one([story()])
    assert sc is not None and [c[0] for c in calls] == ["writer", "check"]
    assert calls[0][1] == "claude-haiku-5-5" and calls[1][1] == "claude-sonnet-5-5"


def test_a_blocker_gets_a_rewrite_with_the_claim_and_a_second_failure_drops(claude):
    calls, answers = claude
    blocker = {"problems": [{"claim": "the 11 billion figure is not in the source", "severity": "blocker"}]}
    answers["writer"] = [good_spec(), good_spec()]
    answers["check"] = [blocker, blocker]
    mark = factcheck.drop_mark()
    assert beat_writer.write_one([story()]) is None
    assert [c[0] for c in calls] == ["writer", "check", "rewrite", "check"]
    drops = factcheck.drops_since(mark)
    assert drops and drops[0]["stage"] == "checker" and "11 billion" in drops[0]["reasons"][0]


def test_a_must_cover_story_gets_two_rewrites_then_the_safe_short_version(claude):
    calls, answers = claude
    blocker = {"problems": [{"claim": "unsupported", "severity": "blocker"}]}
    safe = good_spec(words_per_chapter=20, n=4)
    answers["writer"] = [good_spec(), good_spec(), good_spec(), safe]
    answers["check"] = [blocker, blocker, blocker, {"problems": []}]
    sc = beat_writer.write_one([story()], rewrites=2, safe_fallback=True)
    assert sc is not None and len(sc.beats) == 3
    assert [c[0] for c in calls] == ["writer", "check", "rewrite", "check", "rewrite", "check", "safe version", "check"]


def test_an_invalid_answer_is_rewritten_without_paying_for_a_check(claude):
    calls, answers = claude
    answers["writer"] = [{"chapters": []}, good_spec()]
    answers["check"] = [{"problems": []}]
    assert beat_writer.write_one([story()]) is not None
    assert [c[0] for c in calls] == ["writer", "rewrite", "check"]


def test_no_claude_means_the_day_falls_back(monkeypatch):
    def down(*a, **k):
        raise beat_writer.ClaudeUnavailable("no key")

    monkeypatch.setattr(beat_writer, "_claude", down)
    monkeypatch.setattr(beat_writer, "material", lambda stories: "x")
    assert beat_writer.llm_beat_scripts([story()], 1) is None


def test_must_cover_stories_are_written_first_and_covered_ones_are_skipped(monkeypatch):
    monkeypatch.setattr(beat_writer, "_claude", lambda *a, **k: {"same": []})
    a, b, c = story("Minor tool update"), story("Huge chip ruling"), story("Covered already")
    monkeypatch.setattr(must_cover, "must_titles", lambda: ["Huge chip ruling"])
    monkeypatch.setattr(must_cover, "event_groups", lambda pool: [[s] for s in pool])
    groups = beat_writer._choose([a, b, c], 2, taken={"Covered already"})
    assert [g[0].title for g in groups] == ["Huge chip ruling", "Minor tool update"]


def test_same_news_under_different_headlines_becomes_one_video_and_repeats_are_skipped(monkeypatch):
    a, b = story("Dario Amodei calls to pace the frontier"), story("Anthropic delays AI model training")
    c, d = story("Amazon sells its AI chips"), story("Intel ruling again")
    seen = []

    def fake(model, system, user, schema, what):
        seen.append((what, user))
        return {"same": [{"ids": ["1", "2"], "why": "both are the training delay"}, {"ids": ["4", "A"], "why": "repeat"}]}

    monkeypatch.setattr(beat_writer, "_claude", fake)
    monkeypatch.setattr(must_cover, "must_titles", lambda: ["Anthropic delays AI model training"])
    monkeypatch.setattr(must_cover, "event_groups", lambda pool: [[s] for s in pool])
    groups = beat_writer._choose([a, b, c, d], 3, taken={"Intel faced a choice"})
    assert [[s.title for s in g] for g in groups] == [[b.title, a.title], [c.title]]  # must-cover first
    assert seen[0][0] == "same news" and "[A] Intel faced a choice" in seen[0][1]


def test_a_failed_same_news_check_keeps_the_stories_as_they_were(monkeypatch):
    def down(*a, **k):
        raise beat_writer.ClaudeUnavailable("timeout")

    monkeypatch.setattr(beat_writer, "_claude", down)
    monkeypatch.setattr(must_cover, "must_titles", lambda: [])
    monkeypatch.setattr(must_cover, "event_groups", lambda pool: [[s] for s in pool])
    groups = beat_writer._choose([story("One"), story("Two")], 2, taken=set())
    assert [g[0].title for g in groups] == ["One", "Two"]


def test_the_word_limit_keeps_a_video_under_a_minute():
    assert beat_writer.MAX_WORDS <= 155  # 135 words voiced to 58s on 2026-12-01; 155 to 162 ran 60 to 66s
    assert not beat_writer.validate(good_spec(words_per_chapter=28, n=5))
    assert any("spoken words" in e for e in beat_writer.validate(good_spec(words_per_chapter=40, n=5)))


# --- from the plan to the template's payload ------------------------------------------------------------------------

def _payload(spec):
    sentences, per_line, t = [], [], 0.0
    for ci, ch in enumerate(spec["chapters"]):
        for line in ch["say"]:
            toks = beat_builder._mark(line, ch["emphasis"])
            sentences.append((ci, toks))
            per_line.append([(tok["d"], round(t + 0.25 * k, 3)) for k, tok in enumerate(toks)])
            t += 0.25 * len(toks) + 0.4
    end = spec["ending_question"] + " " + beat_builder.CTA
    toks = beat_builder._mark(end, [])
    sentences.append((len(spec["chapters"]), toks))
    per_line.append([(tok["d"], round(t + 0.25 * k, 3)) for k, tok in enumerate(toks)])
    t += 0.25 * len(toks)
    avatar = {"poses": [{"src": "pose-1.png", "flip": False, "eyes": [{"x": 1}]}], "pose": lambda role: 0}
    return beat_builder.build_payload(spec, [story()], per_line, sentences, t, avatar)


def test_items_props_and_emphasis_land_on_their_words():
    p = _payload(good_spec())
    first = p["chapters"][0]
    donut = first["window"]["views"][0]
    said = {}
    for ph in first["phrases"]:
        for tok in ph["tokens"]:
            said.setdefault(tok["d"], tok["t"])  # the first time each word is spoken
    assert donut["type"] == "donut" and donut["pct"] == 10 and donut["fillAt"] == round(said["percent"] - 0.06, 3)
    assert first["props"][0]["text"] == "10%" and first["props"][0]["at"] == round(said["ten"] - 0.06, 3)
    assert any(tok["em"] for ph in first["phrases"] for tok in ph["tokens"] if tok["d"] == "Intel")
    assert p["avatar"]["blinks"] and p["avatar"]["strong"]


def test_a_cue_that_is_never_spoken_falls_back_inside_its_chapter():
    spec = good_spec()
    spec["chapters"][1]["items"] = [{"label": "Point", "value": "", "detail": "", "cue": "neverspoken"}]
    ch = _payload(spec)["chapters"][1]
    at = ch["window"]["views"][0]["rows"][0]["at"]
    assert ch["start"] < at < ch["end"]


def test_the_ending_keeps_only_its_question_on_screen_with_the_comment_box():
    end = _payload(good_spec())["chapters"][-1]
    assert end["outro"] and end["box"] == "Add a comment…" and end["boxAt"] > end["start"]
    shown = " ".join(tok["d"] for ph in end["phrases"] for tok in ph["tokens"])
    assert shown == "Where should the line be?"


def test_every_visual_kind_becomes_a_template_view():
    items = [{"label": "Opus", "value": "25 min", "detail": "per task", "cue": ""},
             {"label": "Neon", "value": "15 min", "detail": "per task", "cue": ""}]
    kinds = {k: beat_builder.views_for(chapter(["x"], visual=k, items=items, quote="A line.", quote_by="Someone"))[0]["type"]
             for k in beat_writer.VISUALS}
    assert kinds == {"quote": "quote", "share": "donut", "timeline": "timeline", "compare": "cards",
                     "numbers": "rows", "checklist": "rows"}


# --- saved plans and the style switch -------------------------------------------------------------------------------

def test_a_saved_plan_renders_again_without_claude():
    from newsletter_video import plan_manifest as pm

    sc = beat_writer.to_script(good_spec(), [story()])
    entry = pm.entry_from_script(sc, 1)
    assert entry["scene_plan"]["style"] == "beat"
    again = pm.script_from_entry(entry)
    assert beat_writer.spec_for(again) == good_spec() and again.title == sc.title


def test_video_style_beat_renders_with_the_deep_dive_builder(monkeypatch, tmp_path):
    from newsletter_video import video_builder

    monkeypatch.setenv("VIDEO_STYLE", "beat")
    seen = []
    monkeypatch.setattr(beat_builder, "build_beat_short", lambda script, out, audio, kicker, seed: seen.append(out) or out)
    out = video_builder._build_short(beat_writer.to_script(good_spec(), [story()]), tmp_path / "v.mp4", tmp_path / "a.wav",
                                     tmp_path, "", "seed")
    assert seen == [tmp_path / "v.mp4"] and out == tmp_path / "v.mp4"


def test_a_deep_dive_lineup_writes_and_renders_deep_dives(monkeypatch):
    """The live job reads its formats from lineup.json: a 'beat' batch must reach the deep-dive writer, not fall back
    to the explainer (found before go-live on 2026-12-01)."""
    import os
    from datetime import date

    from newsletter_video import lineup

    raw = {"version": 1, "total": 3, "order": "interleave", "slots": {},
           "batches": [{"count": 3, "style": "beat", "name": "Deep dive", "character": "puck"}]}
    checked = lineup.validate(raw)
    slots = lineup.expand(checked, date(2026, 12, 1))
    assert [s["look"]["style"] for s in slots] == ["beat"] * 3 and slots[0]["label"] == "Deep dive"
    seen = []

    def build(editions, n_videos, exclude_titles):
        seen.append((os.environ.get("VIDEO_STYLE"), n_videos))
        return [beat_writer.to_script(good_spec(), [story(f"Story {k}")]) for k in range(n_videos)]

    out = lineup.write_scripts(slots, date(2026, 12, 1), 3, [], set(), build)
    assert seen == [("beat", 3)] and len(out) == 3 and all(s.look["style"] == "beat" for s in out)
    assert lineup.format_label(out[0].lineup) .startswith("Deep dive")
