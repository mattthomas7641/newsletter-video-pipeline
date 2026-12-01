"""Deep dives ("beat" format): one news story per video, written by Claude Haiku from the full article.

Each video is 5 to 7 chapters (hook, what happened, how it works, the numbers, the turn, why it matters), every
chapter with the visual that explains it (a quote, a share of a whole, a timeline, things side by side, numbers, a
checklist) and the word it appears on. It ends on an open question and "Let me know in the comments below."

Chosen by a blind test on 2026-12-01: the owner picked Haiku's scripts 4 of 8 times against Sonnet 3 and DeepSeek 1,
at about a ninth of Sonnet's cost. A second model (BEAT_CHECK_MODEL, default Sonnet) checks each script against the
article for claims the source does not support; a script that fails gets one rewrite with those notes and is dropped
if it still fails (factcheck.note_drop, so the day is refilled from other stories). The checker only judges accuracy:
the blind test showed it does not share the owner's taste.

Switches: BEAT_WRITER_MODEL (default claude-haiku-5-5), BEAT_CHECK_MODEL (default claude-sonnet-5-5), BEAT_CHECK=0
(no accuracy check, for tests), BEAT_PARALLEL (default 4 stories at a time), BEAT_SAME_NEWS=0 (no same-news check).
"""
from __future__ import annotations

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .script_writer import Beat, Script, Story

log = logging.getLogger("newsletter_video")

WRITER_MODEL_DEFAULT = "claude-haiku-5-5"
CHECK_MODEL_DEFAULT = "claude-sonnet-5-5"
MIN_WORDS, MAX_WORDS = 95, 155  # spoken words, not counting the ending question (the prompt asks 115 to 140;
# about 135 words plus the question voices to 58 seconds, and a Short must stay under 60)
SAFE_MIN_WORDS = 70  # the short summary-only version a must-cover story falls back to
MIN_CHAPTERS, MAX_CHAPTERS = 4, 7
CTA = "Let me know in the comments below."
VISUALS = ("quote", "share", "timeline", "compare", "numbers", "checklist")
PROPS = ("none", "big", "pill")

_ITEM = {"type": "object", "additionalProperties": False, "required": ["label", "value", "detail", "cue"],
         "properties": {"label": {"type": "string"}, "value": {"type": "string"}, "detail": {"type": "string"},
                        "cue": {"type": "string"}}}
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["title", "post_caption", "hashtags", "chapters", "ending_question"],
    "properties": {
        "title": {"type": "string"},
        "post_caption": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "chapters": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["label", "say", "emphasis", "visual", "items", "quote", "quote_by", "prop", "prop_text", "prop_cue"],
            "properties": {
                "label": {"type": "string"},
                "say": {"type": "array", "items": {"type": "string"}},
                "emphasis": {"type": "array", "items": {"type": "string"}},
                "visual": {"type": "string", "enum": list(VISUALS)},
                "items": {"type": "array", "items": _ITEM},
                "quote": {"type": "string"}, "quote_by": {"type": "string"},
                "prop": {"type": "string", "enum": list(PROPS)},
                "prop_text": {"type": "string"}, "prop_cue": {"type": "string"}}}},
        "ending_question": {"type": "string"}}}

WRITER_SYSTEM = f"""You write one short vertical video ("deep dive") for Byte Sized AI News: one news story explained in about 50 seconds by a narrator, with a visual on screen for every chapter.

Shape
- 5 to 7 chapters. Each chapter is 1 to 3 short spoken sentences. 115 to 140 spoken words in total, not counting the ending question: count them, and cut if you are over. The video must stay under 60 seconds.
- Chapter 1 is the hook: the news itself (what just happened or changed), told through its most surprising concrete fact, in plain words, 18 words or fewer. Not a background statistic, not the headline read aloud, and not the same words as any quote you use.
- Then: what happened and who is involved, how it works or how it came about, the key numbers, a turn ("but", "the catch", "the wild part") if the story has one, and why it matters to the viewer.
- Every line must add something new. Never restate the hook or an earlier line.
- ending_question: one open-ended question specific to this story that viewers can answer in a sentence (not yes/no), 15 words or fewer. Do not add "let me know in the comments"; that is added for you.

Accuracy (the most important rule)
- Every fact, number, name and date must come from the ARTICLE, the REPORTING or the SUMMARY. Never add outside facts, guesses, or what it "could" mean for the future unless the source says so.
- Never talk about your sources or what they leave out ("the summary says", "the headline frames", "details aren't given"). Say what is known, attributed to who reported it ("Bloomberg reports"); leave out what is not known.
- Keep the source's hedges: "reportedly", "says", "evidence of", "in early tests". Never turn a claim or a goal into a fact. No "first", "only" or "biggest" unless the source says it.
- Attribute claims: "the company says", "according to the lawsuit". Label allegations as allegations. If numbers are a company's own benchmarks, say so.
- A quote is ONE continuous stretch copied character for character from the ARTICLE or the REPORTING. Never join two fragments. If you cannot copy it exactly, use another visual.
- One story: do not bolt on separate findings or side examples that are not part of the main story.

Style
- Spoken English a smart friend would use. Short sentences. Explain any jargon in the same sentence or cut it.
- Write numbers the way they are said ("ten percent", "eleven billion dollars"), years as digits.

Each chapter also has:
- label: 2 to 4 lowercase words naming the chapter ("the catch", "who's buying").
- emphasis: 1 to 3 words copied exactly from that chapter's say lines, shown in colour as they are spoken.
- visual: the one that best EXPLAINS the chapter, and items for it (each item: label = 2 to 5 words, value = a figure or 1 to 3 words, detail = under 8 words, and cue = one word copied exactly from the chapter's say lines, spoken when the item should appear):
  - quote: a striking line from the ARTICLE or REPORTING (fill quote and quote_by; items empty)
  - share: one percentage of a whole (one item: value like "10%", label = of what)
  - timeline: events in order (2 to 4 items: label = event, value = when)
  - compare: two or three things side by side (one item each: label = a short heading, value = the name, detail = one line)
  - numbers: two or three figures (label = what, value = the figure, detail = context)
  - checklist: key points as short phrases (label = the phrase; value and detail empty)
- prop: an optional card beside the narrator: "big" (a short figure such as "10%" or "$0"), "pill" (2 to 4 words), or "none". prop_cue = the word it appears on.

Also: title (the YouTube title, under 70 characters, plain and specific, no clickbait), post_caption (two sentences for the description), hashtags (3 to 5, no # sign).
"""

CHECK_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["problems"],
                "properties": {"problems": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False, "required": ["claim", "severity"],
                    "properties": {"claim": {"type": "string"}, "severity": {"type": "string", "enum": ["blocker", "minor"]}}}}}}
CHECK_SYSTEM = """You check one short news-video script against its source before it is published. List its accuracy problems, each with a severity:
- blocker: a fact, number, name, date, quote or attribution the ARTICLE, REPORTING or SUMMARY does not support; a claim, allegation or goal stated as established fact; a dropped hedge ("reportedly", "says", "in early tests") that changes the meaning; a quote that is not word for word in the ARTICLE or REPORTING.
- minor: anything else (a loose paraphrase that keeps the meaning, a source not named, wording you would improve).
Facts that appear in the SUMMARY or the REPORTING (passages from other publishers) count as supported even if the ARTICLE excerpt is cut short. Judge accuracy only, not style. An empty list means the script is accurate."""


def writer_model() -> str:
    return os.environ.get("BEAT_WRITER_MODEL", "").strip() or WRITER_MODEL_DEFAULT


def check_model() -> str:
    return os.environ.get("BEAT_CHECK_MODEL", "").strip() or CHECK_MODEL_DEFAULT


def _flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    return default if not raw else raw not in ("0", "off", "false", "no")


class ClaudeUnavailable(Exception):
    """No key, or the call kept failing: the day falls back instead of shipping nothing silently."""


def _claude(model: str, system: str, user: str, schema: dict, what: str) -> dict | None:
    """One structured-output call; None when the answer is unusable. Raises ClaudeUnavailable when Claude cannot
    be reached at all."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise ClaudeUnavailable("no ANTHROPIC_API_KEY")
    import anthropic

    from .script_writer import ANTHROPIC_TIMEOUT_SECONDS, WriterNetworkError, _stream_with_retries

    client = anthropic.Anthropic(timeout=ANTHROPIC_TIMEOUT_SECONDS, max_retries=2)
    try:
        msg = _stream_with_retries(client, anthropic, model=model, max_tokens=16000, system=system,
                                   messages=[{"role": "user", "content": user}],
                                   output_config={"format": {"type": "json_schema", "schema": schema}})
    except WriterNetworkError as exc:
        raise ClaudeUnavailable(str(exc)) from exc
    except anthropic.APIError as exc:
        log.warning("Deep dive %s failed (%s: %s)", what, type(exc).__name__, getattr(exc, "message", exc))
        return None
    if msg.stop_reason in ("refusal", "max_tokens"):
        log.warning("Deep dive %s stopped with %s", what, msg.stop_reason)
        return None
    text = next((b.text for b in msg.content if b.type == "text"), "")
    log.info("Claude deep dive %s (%s): %d in / %d out tokens", what, model, msg.usage.input_tokens, msg.usage.output_tokens)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        log.warning("Deep dive %s returned unparseable JSON", what)
        return None


# --- what the writer sees ----------------------------------------------------------------------------------------

def material(stories: list[Story]) -> str:
    """The story (or the same news from several newsletter items): summaries, and each linked article that could be
    read. A paywalled or blocked article leaves the summary, so an important story is still covered."""
    from .factcheck import fetch_article

    from .research import research

    parts = []
    for k, s in enumerate(stories, 1):
        article = fetch_article(getattr(s, "url", "")) if getattr(s, "url", "") else ""
        head = f"ITEM {k}: {s.title}\nSOURCE URL: {s.url}\n\nSUMMARY (from the newsletter):\n{s.summary}\n\n"
        if article:
            parts.append(head + f"ARTICLE (the linked page, possibly cut short):\n{article}")
            continue
        found = research(s)  # paywalled or blocked: what trusted publishers report about the same news
        parts.append(head + "ARTICLE: not available (paywalled or blocked)."
                     + (f"\n\nREPORTING (the same news from other trusted publishers, word for word):\n{found}" if found
                        else " Nothing more was found: use only the SUMMARY."))
    return "\n\n---\n\n".join(parts)


def thin(text: str) -> bool:
    """Only newsletter summaries to go on (no article, no reporting): the video is written short, not padded."""
    return "ARTICLE (" not in text and "REPORTING (" not in text


# --- checking a written script -------------------------------------------------------------------------------------

def _words(text: str) -> list[str]:
    return [w for w in re.split(r"\s+", text.strip()) if w]


def _norm(word: str) -> str:
    return re.sub(r"[^a-z0-9%$#+×/-]", "", word.lower())


def spoken_words(spec: dict) -> int:
    return sum(len(_words(line)) for ch in spec.get("chapters", []) for line in ch.get("say", []))


# The writer describing its material instead of the news ("The summary doesn't describe how the chips perform.",
# 2026-12-01's paywalled Amazon chip story).
_META = re.compile(r"\b(?:the|this|our) (?:summary|headline|newsletter|source material|sources?)\b(?! code)"
                   r"|\b(?:isn't|aren't|wasn't|is not|are not) (?:said|given|described|mentioned|reported)\b", re.I)


def validate(spec: Any, min_words: int = MIN_WORDS) -> list[str]:
    """Hard problems that make a script unusable (a soft one, like a cue word that is not spoken, is repaired
    when the video is built instead)."""
    errors: list[str] = []
    if not isinstance(spec, dict) or not isinstance(spec.get("chapters"), list):
        return ["no chapters"]
    chs = spec["chapters"]
    if not MIN_CHAPTERS <= len(chs) <= MAX_CHAPTERS:
        errors.append(f"{len(chs)} chapters (need {MIN_CHAPTERS} to {MAX_CHAPTERS})")
    for k, ch in enumerate(chs, 1):
        if not [s for s in ch.get("say", []) if str(s).strip()]:
            errors.append(f"chapter {k} says nothing")
        if ch.get("visual") == "quote" and not str(ch.get("quote", "")).strip():
            errors.append(f"chapter {k} is a quote with no quote")
    n = spoken_words(spec)
    if not min_words <= n <= MAX_WORDS:
        errors.append(f"{n} spoken words (need {min_words} to {MAX_WORDS})")
    spoken = " ".join(str(x) for ch in chs for x in ch.get("say", []))
    meta = _META.search(spoken)
    if meta:
        errors.append(f'talks about its sources ("{meta.group(0)}"): say what is known, attributed to who reported it, '
                      "and leave out what is not")
    if not str(spec.get("ending_question", "")).strip().endswith("?"):
        errors.append("the ending is not a question")
    if not str(spec.get("title", "")).strip():
        errors.append("no title")
    return errors


def as_text(spec: dict) -> str:
    lines = [f"TITLE: {spec.get('title', '')}"]
    for k, ch in enumerate(spec.get("chapters", []), 1):
        extra = ""
        if ch.get("visual") == "quote" and ch.get("quote"):
            extra = f' | on screen, quote: "{ch["quote"]}" ({ch.get("quote_by", "")})'
        elif ch.get("items"):
            extra = " | on screen: " + "; ".join(" ".join(x for x in (i.get("label"), i.get("value"), i.get("detail")) if x)
                                                for i in ch["items"])
        if ch.get("prop") in ("big", "pill") and ch.get("prop_text"):
            extra += f" | card: {ch['prop_text']}"
        lines.append(f"[{k}] {' '.join(ch.get('say', []))}{extra}")
    lines.append(f"END: {spec.get('ending_question', '')}")
    return "\n".join(lines)


def check(stories_text: str, spec: dict) -> list[str]:
    """Claims the source does not support ([] = accurate). BEAT_CHECK=0 skips the check."""
    if not _flag("BEAT_CHECK"):
        return []
    out = _claude(check_model(), CHECK_SYSTEM, f"{stories_text}\n\nSCRIPT:\n{as_text(spec)}", CHECK_SCHEMA, "check")
    if out is None:
        return ["the accuracy check could not run"]
    problems = [p for p in out.get("problems") or [] if isinstance(p, dict)]
    minor = [str(p.get("claim", "")) for p in problems if p.get("severity") != "blocker"]
    if minor:
        log.info("Deep dive check: %d minor note(s), not blocking: %s", len(minor), "; ".join(m[:120] for m in minor[:3]))
    return [str(p.get("claim", "")) for p in problems if p.get("severity") == "blocker"]


# --- one video ------------------------------------------------------------------------------------------------------

def to_script(spec: dict, stories: list[Story]) -> Script:
    """The Script the rest of the pipeline knows (narration, metadata, uploads), carrying the deep dive's own plan."""
    chs = spec["chapters"]
    ending = spec["ending_question"].strip()
    beats = [Beat(say=" ".join(ch["say"]).strip(), card=ch.get("label", ""), kind="fact") for ch in chs[1:]]
    script = Script(title=spec["title"].strip(), badge=(chs[0].get("label") or "NEWS").upper()[:24],
                    hook=" ".join(chs[0]["say"]).strip(), beats=beats, outro=f"{ending} {CTA}", stories=list(stories),
                    post_caption=str(spec.get("post_caption", "")).strip(),
                    hashtags=[re.sub(r"[^A-Za-z0-9]", "", h) for h in spec.get("hashtags", []) if re.sub(r"[^A-Za-z0-9]", "", h)][:5],
                    writer="claude")
    script.beat_plan = {"style": "beat", "spec": spec}
    return script


def write_one(stories: list[Story], note: str = "", rewrites: int = 1, safe_fallback: bool = False) -> Script | None:
    """Writes, checks and fixes one deep dive (up to `rewrites` rewrites with the reasons it was sent back); None when
    it never passed (recorded with note_drop). Must-cover stories get one rewrite more than the rest."""
    from . import factcheck

    title = stories[0].title
    text = material(stories)
    short = thin(text)
    floor = SAFE_MIN_WORDS if short else MIN_WORDS
    ask = ("Only the SUMMARY is known about this story: write a SHORT deep dive, 4 or 5 chapters and 70 to 110 "
           "spoken words, from what the SUMMARY says. Do not fill time by saying what is not known."
           if short else "Write the deep-dive script.")
    user = text + ("\n\n" + note if note else "") + "\n\n" + ask
    spec = _claude(writer_model(), WRITER_SYSTEM, user, SCHEMA, "writer")
    errors = validate(spec, min_words=floor) if spec is not None else ["no usable answer"]
    problems = check(text, spec) if not errors else []
    for attempt in range(rewrites):
        if not (errors or problems):
            break
        notes = "\n- ".join((errors or []) + (problems or []))
        fix_user = (user + "\n\nYOUR SCRIPT:\n" + json.dumps(spec or {}) + "\n\nIt was sent back:\n- " + notes
                    + "\n\nRewrite the script fixing every point, keeping every other rule. When a fact cannot be "
                    "supported from the source, leave it out rather than rephrase it.")
        spec = _claude(writer_model(), WRITER_SYSTEM, fix_user, SCHEMA, "rewrite")
        errors = validate(spec, min_words=floor) if spec is not None else ["no usable rewrite"]
        problems = check(text, spec) if not errors else []
    if (errors or problems) and safe_fallback:
        log.info("Deep dive: %r still failing after %d rewrite(s); trying the short summary-only version", title, rewrites)
        safe_user = (text + "\n\nWrite the SHORT, SAFE version of this deep dive: 4 chapters, 80 to 120 spoken words, "
                     "using ONLY statements the SUMMARY makes, close to its own wording, each attributed to its source. "
                     "No quotes (use another visual), no figures that are not in the SUMMARY, nothing about what it "
                     "could mean. Earlier versions were rejected for: " + "; ".join(((errors or []) + (problems or []))[:6]))
        spec = _claude(writer_model(), WRITER_SYSTEM, safe_user, SCHEMA, "safe version")
        errors = validate(spec, min_words=SAFE_MIN_WORDS) if spec is not None else ["no usable safe version"]
        problems = check(text, spec) if not errors else []
        if not (errors or problems):
            log.info("Deep dive: %r kept as the short summary-only version", title)
    if errors or problems:
        factcheck.note_drop("beat", "validator" if errors else "checker", title, stories, (errors or []) + (problems or []))
        return None
    log.info("Deep dive: %r written (%d words, %d chapters)", spec["title"], spoken_words(spec), len(spec["chapters"]))
    return to_script(spec, stories)


SAME_NEWS_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["same"],
                    "properties": {"same": {"type": "array", "items": {
                        "type": "object", "additionalProperties": False, "required": ["ids", "why"],
                        "properties": {"ids": {"type": "array", "items": {"type": "string"}}, "why": {"type": "string"}}}}}}
SAME_NEWS_SYSTEM = """You are given today's candidate stories for short news videos (numbered) and the stories already
made into videos today (lettered). Find stories that report the SAME news event: the same announcement, decision,
deal, release or incident, even when the headlines word it differently (for example "Dario Amodei calls to pace the
frontier" and "Anthropic delays its next model's training" are one event if both are about that delay). Two different
announcements by the same company are NOT the same event. Return each set of two or more ids (numbers and letters as
shown) that are one event, with a few words on why. An empty list means every story is separate news."""
SAME_NEWS_WINDOW = 6  # candidates checked past the day's count, so a merge still leaves enough stories


def _merge_same_news(groups: list[list[Story]], taken: set[str]) -> list[list[Story]]:
    """One cheap call (the writer model) that catches same-news stories the title rules in must_cover miss: they are
    merged into one video (the material of both), and a candidate that repeats news already covered today is
    dropped. 2026-12-01's test day wrote Anthropic's training delay twice from two differently worded headlines.
    Any failure keeps the groups as they were. BEAT_SAME_NEWS=0 switches it off."""
    if not _flag("BEAT_SAME_NEWS") or len(groups) + len(taken) < 2 or not groups:
        return groups
    done = sorted(taken)
    letters = [chr(ord("A") + i) if i < 26 else f"Z{i}" for i in range(len(done))]
    lines = [f"[{i + 1}] {g[0].title}\n{' '.join(str(g[0].summary).split())[:400]}" for i, g in enumerate(groups)]
    lines += [f"[{letters[i]}] {t}" for i, t in enumerate(done)]
    try:
        answer = _claude(writer_model(), SAME_NEWS_SYSTEM, "\n\n".join(lines), SAME_NEWS_SCHEMA, "same news")
    except ClaudeUnavailable as exc:
        log.warning("Deep dive same-news check skipped (%s)", exc)
        return groups
    if not answer:
        return groups
    parent = list(range(len(groups)))

    def find(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    covered: set[int] = set()
    for item in answer.get("same") or []:
        ids = [str(x).strip().strip("[]") for x in item.get("ids") or []]
        nums = sorted({int(x) - 1 for x in ids if x.isdigit() and 0 < int(x) <= len(groups)})
        if any(x in letters for x in ids):
            covered.update(nums)
            if nums:
                log.info("Deep dive: skipping %s (already covered today: %s)",
                         "; ".join(repr(groups[k][0].title[:50]) for k in nums), item.get("why", ""))
            continue
        for k in nums[1:]:
            parent[find(k)] = find(nums[0])
        if len(nums) > 1:
            log.info("Deep dive: one video for the same news: %s (%s)",
                     "; ".join(repr(groups[k][0].title[:50]) for k in nums), item.get("why", ""))
    merged: dict[int, list[Story]] = {}
    for k, g in enumerate(groups):
        if k in covered or find(k) in covered:
            continue
        merged.setdefault(find(k), []).extend(g)
    return list(merged.values())


def _choose(pool: list[Story], n: int, taken: set[str]) -> list[list[Story]]:
    """The day's stories, one video each: must-cover stories first (in Jev's order), then the rest; items about the
    same news become one video (must_cover's title rules, then _merge_same_news); a story already covered today is
    skipped."""
    from . import must_cover

    groups = [g for g in must_cover.event_groups(pool) if not any(s.title in taken for s in g)]
    must = set(must_cover.must_titles())

    def order(gs):  # stable: keeps Jev's order otherwise
        return sorted(gs, key=lambda g: 0 if any(s.title in must for s in g) else 1)

    groups = order(groups)
    head = order(_merge_same_news(groups[: n + SAME_NEWS_WINDOW], taken))
    return head[:n]


def llm_beat_scripts(pool: list[Story], n: int, done: list[Script] | None = None,
                     notes: dict[str, list[str]] | None = None) -> list[Script] | None:
    """The deep-dive writer for script_writer.with_refill: up to `n` videos from `pool`. None when Claude could not
    be used at all (the day then falls back); a shorter list when some videos were dropped."""
    taken = {st.title for sc in (done or []) for st in sc.stories}
    groups = _choose(pool, n, taken)
    if not groups:
        return []

    from . import must_cover

    must = set(must_cover.must_titles())

    def one(group):
        why = [r for s in group for r in (notes or {}).get(s.title, [])]
        note = ("An earlier script about this story was rejected: " + "; ".join(why[:6])) if why else ""
        important = any(s.title in must for s in group)
        return write_one(group, note, rewrites=2 if important else 1, safe_fallback=important)

    workers = max(1, int(os.environ.get("BEAT_PARALLEL", "4") or 4))
    try:
        with ThreadPoolExecutor(max_workers=min(workers, len(groups))) as pool_:
            results = list(pool_.map(one, groups))
    except ClaudeUnavailable as exc:
        log.warning("Deep dive writer unavailable (%s)", exc)
        return None
    return [s for s in results if s is not None]


def plan_dict(script: Script) -> dict | None:
    return getattr(script, "beat_plan", None)


def is_beat_plan(raw: Any) -> bool:
    return isinstance(raw, dict) and raw.get("style") == "beat" and isinstance(raw.get("spec"), dict)


def structural_spec(script: Script) -> dict:
    """A plain plan for a script written without the deep-dive writer (the rule-based fallback): each beat a chapter
    with its card text as a checklist line."""
    chapters = [{"label": "the news", "say": [script.hook], "emphasis": [], "visual": "checklist",
                 "items": [{"label": script.title, "value": "", "detail": "", "cue": ""}], "quote": "", "quote_by": "",
                 "prop": "none", "prop_text": "", "prop_cue": ""}]
    for b in script.beats:
        chapters.append({"label": (b.card or "the details")[:24].lower(), "say": [b.say], "emphasis": [],
                         "visual": "checklist", "items": [{"label": (b.card or b.say)[:48], "value": "", "detail": "", "cue": ""}],
                         "quote": "", "quote_by": "", "prop": "none", "prop_text": "", "prop_cue": ""})
    question = script.outro.split("?")[0] + "?" if "?" in script.outro else "What do you make of this?"
    return {"title": script.title, "post_caption": script.post_caption, "hashtags": script.hashtags,
            "chapters": chapters, "ending_question": question}


def spec_for(script: Script) -> dict:
    plan = getattr(script, "beat_plan", None)
    if is_beat_plan(plan):
        return plan["spec"]
    log.warning("Deep dive: %r has no plan of its own; rendering a plain one from its script", getattr(script, "title", "?"))
    return structural_spec(script)
