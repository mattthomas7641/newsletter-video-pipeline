"""Turns the day's TLDR stories into a few 40-60 second explainer scripts.

With TYPESAFE_API_KEY set, Jev (TypeSafe AI's decision model) first
classifies and scores every candidate story — in scope for the channel?
how newsworthy? — so only the ones that clear that bar are even offered to
the writer (see _jev_rank_candidates). Jev decides, it doesn't generate
text, so the actual writing still goes to Claude.

With ANTHROPIC_API_KEY set, Claude acts as the channel's head writer: it
picks the most interesting technology stories, may combine related ones
into one video, and writes a hook, spoken beats with punchier on-screen
cards, and an outro (see WRITER_SYSTEM). Without a key, a rule-based writer
groups the top-ranked stories into videos of the same length.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import zlib
from dataclasses import dataclass, field
from typing import Any

from .factcheck import EVIDENCE_SCHEMA, SCOPE_NOTE
from .scraper import Edition, Story

log = logging.getLogger("newsletter_video")

DEFAULT_VIDEOS_PER_DAY = 3  # overridden by VIDEOS_PER_DAY in .env
TITLE_SIMILARITY_THRESHOLD = 0.6  # for deduping the same story across editions

LOW_PRIORITY_EDITIONS = {"marketing"}
# Sections that aren't the channel's kind of tech news (pure science: physics,
# space, biology). Their stories are never offered to either writer.
EXCLUDED_SECTIONS = {"science & futuristic technology"}
# The default voice speaks ~2.5 words/s at the pipeline's 1.1x speed (numbers
# and prices take longer to say), so this word budget for hook + beats +
# outro lands each video at roughly 40-45 seconds. video_builder speeds up
# any narration that would still run past 45 seconds.
MIN_WORDS = 98
MAX_WORDS = 110

WRITER_MODEL = "claude-sonnet-5-5"
DEFAULT_WRITER_EFFORT = "medium"  # tested: same quality as default at ~4x fewer output tokens; low writes short, repetitive scripts

BADGE_ALIASES = {
    "big tech & startups": "BIG TECH",
    "science & futuristic technology": "SCI-TECH",
    "programming, design & data science": "DEV",
    "headlines & launches": "AI NEWS",
    "deep dives & analysis": "DEEP DIVE",
    "miscellaneous": "NEWS",
    "quick links": "LINKS",
}

# Generic capitalized words that shouldn't be picked as a "highlight" just
# because they start a sentence.
_HIGHLIGHT_STOPWORDS = {
    "the", "a", "an", "this", "that", "these", "those", "new", "after",
    "with", "how", "why", "what", "it", "its", "as", "in", "on", "for",
}


@dataclass
class Beat:
    say: str  # spoken by the voice
    card: str  # on-screen text shown while it's spoken
    highlight: str | None = None  # substring of `card` to draw highlighted
    kind: str = "fact"  # "fact" or "stat"
    stat: str = ""  # the big number shown on a "stat" card


@dataclass
class Script:
    title: str  # video title for posting; also names the file
    badge: str
    hook: str  # spoken + shown big before the first beat
    beats: list[Beat]
    outro: str  # spoken + shown as the closing card
    stories: list[Story] = field(default_factory=list)
    post_caption: str = ""  # text for the YouTube description / TikTok caption
    hashtags: list[str] = field(default_factory=list)
    writer: str = ""  # "claude" or "heuristic": run_pipeline refuses to publish fallback scripts publicly
    # Per-video look overrides (see look.py): None or empty means "the
    # defaults from .env", which is what the unattended daily run always uses.
    look: dict | None = field(default=None, repr=False)
    # Where this video came from in the day's lineup (lineup.py): batch, slot, format. None without a lineup.
    lineup: dict | None = field(default=None, repr=False)
    # The avatar explainer's scene list (avx_writer.py), as avx_builder.build_avx takes it, without the
    # per-video colours (the look adds those at render time). None for the other formats; hook, beats and
    # outro then still hold the same spoken lines, so narration, metadata and uploads work unchanged.
    avx_scenes: list | None = field(default=None, repr=False)
    # The fact check's compact record (factcheck.record): verdicts, evidence per line, repairs. Stored in the
    # sidecar and the plan entry so the owner can see why a video was accepted. None when it never ran.
    fact_check: dict | None = field(default=None, repr=False)
    # The deep dive's plan (beat_writer.py: {"style": "beat", "spec": ...}). None for the other formats.
    beat_plan: dict | None = field(default=None, repr=False)

    @property
    def narration(self) -> str:
        """Everything the voice says, in order; video_builder relies on this
        exact joining to place the hook words and each beat in the audio."""
        parts = [self.hook] + [b.say for b in self.beats] + [self.outro]
        return " ".join(_sentence(p) for p in parts if p)

    @property
    def word_count(self) -> int:
        return len(self.narration.split())


def _normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", title.lower()).strip()


def _dedupe_stories(editions: list[Edition]) -> list[Story]:
    """The same story often runs in multiple TLDR editions on the same day
    (e.g. a big AI launch in both `tech` and `ai`) — drop near-duplicate
    titles, keeping the first (earliest-section) occurrence."""
    seen: list[str] = []
    unique: list[Story] = []
    for edition in editions:
        for story in edition.stories:
            norm = _normalize_title(story.title)
            if any(
                difflib.SequenceMatcher(None, norm, s).ratio() > TITLE_SIMILARITY_THRESHOLD
                for s in seen
            ):
                continue
            seen.append(norm)
            unique.append(story)
    return unique


def _heuristic_rank(editions: list[Edition], candidates: list[Story], n: int) -> list[Story]:
    """No-LLM fallback: TLDR already orders each edition's own sections by
    importance, so ranking by (how early that section appears in its
    edition) approximates "most important" without an API call."""
    section_order: dict[str, list[str]] = {}
    for edition in editions:
        order: list[str] = []
        for story in edition.stories:
            if story.section not in order:
                order.append(story.section)
        section_order[edition.slug] = order

    def rank_key(story: Story) -> int:
        order = section_order.get(story.edition, [])
        return order.index(story.section) if story.section in order else len(order)

    return sorted(candidates, key=rank_key)[:n]


_STAT_RE = re.compile(
    r"\$\d[\d,.]*\d?(?:\s?(?:[KMBT]\b|thousand\b|million\b|billion\b|trillion\b))?"
    r"|\b\d+(?:\.\d+)?\s?%"
    r"|\b\d+(?:\.\d+)?x\b"
    r"|\b\d[\d,.]*\s(?:thousand|million|billion|trillion)\b"
    r"|\b(?:one|two|three|five|ten|hundred)-(?:thousand|million|billion|trillion)\b"
    r"|\b\d{1,3}(?:,\d{3})+\b",
    re.IGNORECASE,
)
# A capitalized word, optionally followed by more capitalized words or
# version numbers ("Claude Haiku 5.5", "Gemini 3.6 Flash").
_NAME_RE = re.compile(r"\b[A-Z][\w-]*(?:\s+(?:[A-Z][\w-]*|\d+(?:\.\d+)*)){0,2}")


def _pick_highlight(text: str) -> str | None:
    """Picks the one phrase worth visually highlighting in a card: a
    number/amount if there is one (most "important item" signal), else the
    most prominent proper-noun-looking phrase. A lone capitalized word at the
    very start of the text is just sentence case ("However", "Experts"), so
    it only counts if it's part of a multi-word name or brand-cased."""
    stat = _STAT_RE.search(text)
    if stat:
        return stat.group(0).strip()

    for match in _NAME_RE.finditer(text):
        words = match.group(0).rstrip(".-").split()
        while words and words[0].lower() in _HIGHLIGHT_STOPWORDS:
            words.pop(0)
        phrase = " ".join(words)
        if len(phrase) <= 2:
            continue
        is_brand = bool(re.search(r"[A-Z0-9]", phrase[1:]))  # OpenAI, GitHub, GPT5
        if match.start() == 0 and len(words) == 1 and not is_brand:
            continue
        return phrase

    count = re.search(r"\b\d{2,}\b", text)
    return count.group(0) if count else None


MAX_SUMMARY_CARDS = 2
MAX_SUMMARY_CHARS = 220


def _summary_sentences(summary: str) -> list[str]:
    """Splits the summary into whole sentences (one card each) so narration
    never stops mid-sentence; keeps at most MAX_SUMMARY_CARDS sentences and
    roughly MAX_SUMMARY_CHARS characters, always keeping the first."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", summary.strip()) if s.strip()]
    kept: list[str] = []
    total = 0
    for sentence in sentences:
        if kept and (len(kept) >= MAX_SUMMARY_CARDS or total + len(sentence) > MAX_SUMMARY_CHARS):
            break
        kept.append(sentence)
        total += len(sentence)
    return kept


def _badge_for(section: str) -> str:
    alias = BADGE_ALIASES.get(section.strip().lower())
    return alias or section.split("&")[0].strip().upper()[:14]


_SURPRISE_RE = re.compile(
    r"\b(?:no one|nobody|no human|can't|cannot|impossible|fail\w*|bans?|banned|lawsuit|sue[ds]?|"
    r"leak\w*|fired|layoffs?|shut\w*|hack\w*|breach\w*|warn\w*|crisis|backlash|secret\w*)\b",
    re.IGNORECASE,
)
_RELEASE_RE = re.compile(
    r"\b(?:launch\w*|releas\w*|introduc\w*|unveil\w*|debut\w*|ships?|announc\w*|"
    r"available|rolls? out|new)\b|\b\d+\.\d+\b",
    re.IGNORECASE,
)
_HOOKS = {
    "surprise": [
        "Okay, this one is genuinely wild.",
        "Nobody saw this one coming.",
        "This is the strangest tech story of the day.",
    ],
    "release": [
        "{name} just dropped. Here's what actually matters.",
        "Everyone's about to be talking about {name}.",
        "{name} is here, and it's a bigger deal than it sounds.",
    ],
    "stat": [
        "Wait until you hear this number.",
        "One number explains this whole story.",
        "This number is kind of insane.",
    ],
    "named": [
        "{name} just made a move you need to know about.",
        "Here's what {name} just did, in twenty seconds.",
    ],
    "plain": [
        "Here's the tech story you'll hear about all day.",
        "This one's worth twenty seconds of your time.",
    ],
}


def _lead_name(story: Story) -> str | None:
    """The leading product/company name in the title ("Claude Haiku 5.5"),
    if the title starts with one."""
    match = _NAME_RE.match(story.title)
    if not match:
        return None
    words = match.group(0).rstrip(".-").split()
    while words and words[0].lower() in _HIGHLIGHT_STOPWORDS:
        words.pop(0)
    # Sentence-case titles capitalize their opening verb ("Sharing AI progress").
    if words and re.fullmatch(r"[A-Z][a-z]+(?:ing|ed)", words[0]):
        words.pop(0)
    name = " ".join(words)
    if len(name) <= 2 or (len(words) == 1 and not re.search(r"[A-Z0-9]", name[1:])):
        return None
    return name


def _heuristic_hook(story: Story) -> str:
    """No-LLM fallback: picks a hook style from what the story is (surprising,
    a release, number-driven...), rotating phrasings deterministically by
    title so reruns of a day produce the same video."""
    text = f"{story.title} {story.summary}"
    name = _lead_name(story)
    if _SURPRISE_RE.search(text):
        kind = "surprise"
    elif name and _RELEASE_RE.search(text):
        kind = "release"
    elif _STAT_RE.search(text):
        kind = "stat"
    elif name:
        kind = "named"
    else:
        kind = "plain"
    options = _HOOKS[kind]
    return options[zlib.crc32(story.title.encode()) % len(options)].format(name=name)


_OUTROS = [
    "Which of these surprised you most? Tell me below.",
    "Follow for tomorrow's tech news in under a minute.",
    "Would you use this? Let me know in the comments.",
]


def _sentence(text: str) -> str:
    text = text.strip()
    return text if text.endswith((".", "!", "?")) else f"{text}."


MAX_CARD_WORDS = 12
_CLAUSE_BREAK_RE = re.compile(r",\s|\s[—–-]\s|:\s|;\s|\s(?:and|but|which|while|after|as|to)\s")


def _card_text(text: str) -> str:
    """Shortens a spoken sentence into on-screen card text: its first clause
    if that's a sensible length, else its first MAX_CARD_WORDS words."""
    text = text.strip().rstrip(".")
    words = text.split()
    if len(words) <= MAX_CARD_WORDS:
        return text
    for match in _CLAUSE_BREAK_RE.finditer(text):
        clause_words = len(text[: match.start()].split())
        if 5 <= clause_words <= MAX_CARD_WORDS:
            return text[: match.start()]
    return " ".join(words[:MAX_CARD_WORDS - 2]) + "…"


def _make_beat(text: str) -> Beat:
    card = _card_text(text)
    highlight = _pick_highlight(card)
    is_stat = bool(highlight and _STAT_RE.fullmatch(highlight))
    return Beat(say=text, card=card, highlight=highlight,
                kind="stat" if is_stat else "fact", stat=highlight if is_stat else "")


def _story_beats(story: Story, first: bool) -> list[Beat]:
    sentences = _summary_sentences(story.summary)
    # "Claude Haiku 5.5" + "Claude Haiku 5.5 is Anthropic's..." would say the
    # name twice in a row; the first sentence works as the headline there.
    if sentences and sentences[0].lower().startswith(story.title.rstrip(".").lower()):
        texts = sentences
    else:
        texts = [story.title] + sentences
    beats = [_make_beat(t) for t in texts]
    if not first:
        beats[0].say = f"Next up. {_sentence(beats[0].say)}"
    return beats


def _heuristic_scripts(editions: list[Edition], candidates: list[Story], n_videos: int) -> list[Script]:
    """No-LLM fallback: walks the ranked stories, filling each video with
    stories (grouped by edition, so related topics share a video) until it
    reaches the 40-60 second word budget."""
    ranked = _heuristic_rank(editions, candidates, len(candidates))
    # Marketing tips aren't tech news; use them only if nothing else is left.
    ranked.sort(key=lambda s: s.edition in LOW_PRIORITY_EDITIONS)
    scripts: list[Script] = []
    pool = list(ranked)
    while pool and len(scripts) < n_videos:
        lead = pool.pop(0)
        hook = _heuristic_hook(lead)
        outro = _OUTROS[zlib.crc32(lead.title.encode()) % len(_OUTROS)]
        script = Script(title=lead.title, badge=_badge_for(lead.section), hook=hook,
                        beats=_story_beats(lead, first=True), outro=outro, stories=[lead], writer="heuristic")
        same_edition = [s for s in pool if s.edition == lead.edition]
        for story in same_edition + [s for s in pool if s.edition != lead.edition]:
            if script.word_count >= MIN_WORDS:
                break
            beats = _story_beats(story, first=False)
            extra = sum(len(b.say.split()) for b in beats)
            if script.word_count + extra > MAX_WORDS:
                continue
            script.beats += beats
            script.stories.append(story)
            pool.remove(story)
        scripts.append(script)
    return scripts


WRITER_SYSTEM = """\
You are the head writer for a daily tech-news channel on TikTok and YouTube Shorts. \
Each video is narrated by a friendly cartoon explainer while punchy text cards pop up \
on screen. Your viewers are curious, tech-savvy people aged 18-35 who scroll fast and \
leave the moment a video gets boring or generic.

Your job: read today's newsletter stories and write the day's videos.

Choosing what to cover
- The channel covers technology: AI and AI models, software and developer tools, big \
tech companies and startups, chips and hardware, gadgets, apps and platforms, \
cybersecurity, and the money and policy fights around them.
- Pick the most interesting of those stories: surprising, consequential, weird, or \
genuinely useful to know. Big launches, real numbers, power moves between companies, \
failures, and things that change how people work or live.
- Do not cover pure science (physics, space, biology, medicine, climate) unless the \
story is really about a tech product or company.
@SCOPE@- Skip sponsored items, job posts, generic marketing or growth advice, and minor \
product updates unless something about them is genuinely remarkable.
- One video may cover a single big story, or combine 2-3 stories that share a real \
thread (a price war, a race between labs, a trend). Combine only when the connection \
makes the video better; never pad with unrelated stories.
- Never cover the same story in two videos. Newsletters often repeat a story under \
different titles; treat those as one.

Writing each video
- Length: 100-110 spoken words in total across hook, beats, and outro. The voice \
speaks about 2.5 words per second, so that is 40-44 seconds. Never exceed 112 words. \
Numbers, prices, and version names take longer to say, so use only the ones that matter.
- Hook (first line, at most 12 words): open a curiosity gap or lead with the single \
most surprising concrete fact. Never open with a greeting, "In today's news", or a \
question you then answer with "well...".
- Beats (4-6): each `say` is one or two short sentences, conversational, as if \
explaining to a smart friend. Use specific names and numbers. Build momentum: the \
what, then the surprising detail, then why it matters to the viewer, and the catch or \
the open question if there is one. Vary sentence length. When moving to a second \
story, bridge it with the shared thread rather than "next up".
- Each beat has a `card`: the on-screen text, at most 10 words, punchier than the \
spoken line and never a copy of it. `highlight` is the 1-4 most important words, \
copied exactly from `card`.
- When a beat is built around a number, set `kind` to "stat" and put the number, \
written short, in `stat` ("$0.10", "372", "1 trillion", "5x"); otherwise `kind` is \
"fact" and `stat` is "". The stat is shown huge above the card text, so the card \
text must not repeat that number: it says what the number means ("per million \
input tokens", "proofs no human has read").
- Outro (at most 12 words): a reason to comment or follow, tied to this video's topic.
- `title`: a scroll-stopping post title under 70 characters. `badge`: a 1-2 word \
topic label in capitals, under 14 characters.
- `post_caption`: the text posted under the video, 1-3 short sentences: what \
happened and why it matters, plus a question that invites comments. Not a copy of \
the hook. `hashtags`: 3-5 relevant hashtags without the # sign, e.g. "openai", \
"technews"; no "shorts".

Accuracy and tone
- Use only facts present in the provided stories. Do not invent numbers, quotes, or \
outcomes; say "reportedly" for anything the source frames as a report or rumor.
- Be energetic but credible: no hype words such as "game-changer", "revolutionary", \
or "insane", no emojis, no hashtags.
- `say` is read by a text-to-speech voice: write it exactly as it should be spoken, \
with no URLs, parentheses, bullet characters, or markdown. Write money and units in \
words ("ten cents per million tokens", "1.8 billion dollars", "five times cheaper"); \
symbols like "$0.10" belong only in `card` and `stat`. Spell made-up or blended \
words the way they should sound ("Mathocalypse" → "Math-apocalypse") in `say`, \
keeping the original spelling in `card`.
"""

# The writer's evidence per spoken line (factcheck.EVIDENCE_SCHEMA): line 1 = the hook, then each beat, the outro.
_EVIDENCE_SCHEMA = EVIDENCE_SCHEMA

_WRITER_SCHEMA = {
    "type": "object",
    "properties": {
        "videos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "badge": {"type": "string"},
                    "story_ids": {"type": "array", "items": {"type": "integer"}},
                    "hook": {"type": "string"},
                    "beats": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "say": {"type": "string"},
                                "card": {"type": "string"},
                                "highlight": {"type": "string"},
                                "kind": {"type": "string", "enum": ["fact", "stat"]},
                                "stat": {"type": "string"},
                            },
                            "required": ["say", "card", "highlight", "kind", "stat"],
                            "additionalProperties": False,
                        },
                    },
                    "outro": {"type": "string"},
                    "post_caption": {"type": "string"},
                    "hashtags": {"type": "array", "items": {"type": "string"}},
                    "evidence": _EVIDENCE_SCHEMA,
                },
                "required": ["title", "badge", "story_ids", "hook", "beats", "outro",
                             "post_caption", "hashtags", "evidence"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["videos"],
    "additionalProperties": False,
}


WRITER_SYSTEM = WRITER_SYSTEM.replace("@SCOPE@", SCOPE_NOTE)

# Per-read timeout for the Claude call. Without one, a connection that went
# stale while the Mac slept hung the whole run for hours (2026-10-16).
ANTHROPIC_TIMEOUT_SECONDS = 180.0
LLM_SUMMARY_CHARS = 400  # what Jev sees: enough to judge scope and newsworthiness
# What the writers see: the whole blurb. Trimmed to 400, a story lost the half that made it a story and the
# video was stretched (and garbled) from what was left; the fact check judges against the whole blurb too.
WRITER_SUMMARY_CHARS = 900


def _trim(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(". ", 1)[0]  # end on a whole sentence when possible
    return (cut if len(cut) > limit // 2 else text[:limit].rsplit(" ", 1)[0]) + "…"


# Jev (TypeSafe AI) pre-filters/ranks candidates before the writer sees them.
# Keep at least this many candidates per requested video so the writer still
# has real choice (and room to combine related stories) — Jev narrows the
# field, it doesn't make the final pick.
JEV_POOL_MULTIPLIER = 3
JEV_MIN_POOL = 15
JEV_IN_SCOPE_THRESHOLD = 0.5  # Noul: probability-of-yes below this is excluded

_JEV_IN_SCOPE_INSTRUCTIONS = (
    "This story is genuine technology news worth a tech-news channel covering: AI "
    "and AI models, software and developer tools, big tech companies and startups, "
    "chips and hardware, gadgets, apps and platforms, cybersecurity, or the money "
    "and policy fights around those. It is NOT a sponsored item, job posting, "
    "generic marketing or growth advice, pure science (physics, space, biology, "
    "medicine, climate) unrelated to a tech product or company, or a minor/routine "
    "update not worth its own video."
)
# The second way into scope (owner-approved 2026-11-09): major corporate, legal, regulatory and national-security
# news about big tech, chip and AI companies and their leaders (a CEO investigation, a lawsuit, export controls,
# espionage, a board decision). Asked as its own question in the same Jev call, so the general question above is
# unchanged: widening that wording pushed borderline tech stories out (measured on the 2026-11-06 and 2026-11-09
# editions), while this narrow question let exactly one more story in (Nvidia's investigation of its CEO, 0.28 on
# the general question, 0.86 here) and nothing else. A story is in scope when either question clears the threshold.
_JEV_CORPORATE_INSTRUCTIONS = (
    "This story is about a major investigation, lawsuit, regulatory or national-security action, export control, "
    "espionage concern, board decision or leadership change at a big tech company, chip company or AI lab, or about "
    "the conduct of its leaders, and it matters for the company, its chips, AI or products, or tech policy. It is NOT "
    "personal gossip with no company impact, a sponsored item, a job posting, marketing or growth advice, or pure science."
)
# The third way into scope (2026-11-10), and the ranking signal: "would a well-informed person following AI and tech
# want to know this today?". Measured on 595 stories (two weeks of all four newsletters, Claude-labelled must-cover /
# worth-covering / skip): the two questions above let in only 75% of the must-cover stories (Meta's $95B offering,
# Anthropic's IPO filing, SpaceX's $40B chip debt, GPT-6 Cyber and Mistral's trillion-parameter weights were all
# below 0.5 on the topic question), because their long list of exclusions pulled the scores of plainly on-topic news
# down. This question, at 0.4, catches 99% of them and lets in 7% of the skip pile. Added to the union, with the
# score also added to the ranking, the writer's top-30 pool holds 83 of 83 must-cover stories (it held 61).
JEV_IMPORTANT_THRESHOLD = 0.4
_JEV_IMPORTANT_INSTRUCTIONS = (
    "Would a well-informed person who follows AI and technology want to know this today? Yes for: new frontier "
    "model or product launches, big money moves (funding, IPO, acquisitions, billion-dollar compute or chip deals), "
    "major legal, regulatory, security or national-security events, leadership or governance news at major tech or "
    "AI companies, and genuine AI capability breakthroughs. No for tutorials, opinion essays, growth, marketing or "
    "fundraising advice, minor features, and routine updates."
)
_JEV_NEWSWORTHINESS_INSTRUCTIONS = (
    "How interesting and worth covering this story is for a curious, tech-savvy "
    "audience that scrolls fast and leaves the moment something feels boring or "
    "generic: is it surprising, consequential, weird, or genuinely useful to know?"
)
_JEV_NEWSWORTHINESS_LEVELS = [
    "Low: minor, routine, generic, or sponsored-feeling",
    "Medium: solid tech news, but not particularly surprising or consequential",
    "High: surprising, consequential, weird, or genuinely useful to know",
]


def _jev_rank_candidates(candidates: list[Story], n_videos: int) -> list[Story] | None:
    """Pre-filters and ranks candidates with Jev (TypeSafe AI's decision
    model, a fast classifier/scorer, not a text generator) before the writer
    ever sees them: Jev decides what's in scope and how newsworthy each
    story is; the writer still makes the final pick, may combine stories,
    and does the actual writing. Returns None (every candidate goes to the
    writer unranked) if Jev isn't configured, or if the very first call
    fails (treated as Jev being unavailable, not a one-off story problem)."""
    if not os.environ.get("TYPESAFE_API_KEY"):
        return None
    try:
        import typesafe_sdk as ts
    except ImportError:
        return None

    questions = {
        "in_scope": ts.Noul(instructions=_JEV_IN_SCOPE_INSTRUCTIONS),
        "corporate": ts.Noul(instructions=_JEV_CORPORATE_INSTRUCTIONS),
        "important": ts.Noul(instructions=_JEV_IMPORTANT_INSTRUCTIONS),
        "newsworthiness": ts.Score(
            instructions=_JEV_NEWSWORTHINESS_INSTRUCTIONS,
            criteria=_JEV_NEWSWORTHINESS_LEVELS,
        ),
    }
    client = ts.TypeSafeClient()
    scored: list[tuple[float, Story]] = []
    for i, story in enumerate(candidates):
        state = f"{story.title}\n\n{_trim(story.summary, LLM_SUMMARY_CHARS)}"
        try:
            response = client.system_one(state=state, questions=questions)
        except ts.TypeSafeError as exc:
            if i == 0:
                log.warning("Jev unavailable (%s); writer will see all candidates unranked",
                           type(exc).__name__)
                return None
            log.warning("Jev scoring failed for %r (%s); keeping it unranked rather than dropping it",
                       story.title, type(exc).__name__)
            scored.append((0.0, story))
            continue
        if not _jev_in_scope(response.answers):
            continue
        JEV_IMPORTANCE[story.title] = _jev_importance(response.answers)
        scored.append((response.answers["newsworthiness"].score + _jev_importance(response.answers), story))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    pool_size = max(n_videos * JEV_POOL_MULTIPLIER, JEV_MIN_POOL)
    ranked = [story for _, story in scored[:pool_size]]
    log.info("Jev: %d/%d candidates in scope, top %d passed to the writer",
             len(scored), len(candidates), len(ranked))
    return ranked  # may legitimately be [] if nothing cleared the bar — not the same as Jev being unavailable


JEV_IMPORTANCE: dict[str, float] = {}  # this run's "would a well-informed person want to know this" per story title


def _jev_importance(answers) -> float:
    """The "would a well-informed person want to know this" probability (0 when the question was not asked)."""
    important = answers.get("important") if hasattr(answers, "get") else None
    return float(important.noul) if important is not None else 0.0


def _jev_in_scope(answers) -> bool:
    """In scope by the general question, by the corporate/legal/national-security one, or because a well-informed
    follower of AI and tech would want to know it."""
    corporate = answers.get("corporate") if hasattr(answers, "get") else None
    return (answers["in_scope"].noul >= JEV_IN_SCOPE_THRESHOLD
            or (corporate is not None and corporate.noul >= JEV_IN_SCOPE_THRESHOLD)
            or _jev_importance(answers) >= JEV_IMPORTANT_THRESHOLD)


class WriterNetworkError(Exception):
    """The Claude call kept failing on network errors after every retry."""


RETRY_DELAYS_SECONDS = (5, 20, 60)


def _is_transient(exc: Exception, anthropic) -> bool:
    """Network-level and server-side failures worth retrying. A dropped or
    stale connection (e.g. after the Mac slept) can surface mid-stream as a
    raw httpx error the SDK doesn't wrap or retry."""
    status_cls = getattr(anthropic, "APIStatusError", ())
    if status_cls and isinstance(exc, status_cls):
        return exc.status_code in (408, 409, 429) or exc.status_code >= 500
    transient = tuple(c for c in (getattr(anthropic, "APIConnectionError", None),
                                   getattr(anthropic, "APITimeoutError", None)) if c)
    return isinstance(exc, transient + (OSError, TimeoutError)) or type(exc).__module__.startswith("httpx")


def _stream_with_retries(client, anthropic, **kwargs):
    """One streamed Claude call, retried on transient network errors."""
    import time

    last: Exception | None = None
    for attempt, delay in enumerate((0,) + RETRY_DELAYS_SECONDS, start=1):
        if delay:
            time.sleep(delay)
        try:
            with client.beta.messages.stream(**kwargs) as stream:
                return stream.get_final_message()
        except Exception as exc:  # noqa: BLE001 - classified below
            if not _is_transient(exc, anthropic):
                raise
            last = exc
            log.warning("Claude call failed (%s); attempt %d of %d", type(exc).__name__,
                        attempt, 1 + len(RETRY_DELAYS_SECONDS))
    raise WriterNetworkError(f"{type(last).__name__}: {last}") from last


def _writer_system() -> str:
    """WRITER_SYSTEM plus the grounding rules and the active character's persona, if it has one."""
    from .characters import active
    from .factcheck import GROUNDING_RULES

    base = WRITER_SYSTEM + GROUNDING_RULES
    character = active()
    if not (character and character.persona):
        return base
    return (
        base
        + f"\nNarrator character\n- The narrator is {character.name}: {character.persona.rstrip('. ')}. "
        "This shapes tone and word choice only. Every fact, number and claim must still come "
        "from the stories, and the word budget and spoken-text rules above still apply.\n"
    )


def _call_cards_writer(user: str) -> list | None:
    """One structured-output call of the avatar cards writer: its videos list, or None when Claude is
    unavailable or the answer is unusable."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
    except ImportError:
        return None
    try:
        output_config = {"format": {"type": "json_schema", "schema": _WRITER_SCHEMA}}
        effort = os.environ.get("WRITER_EFFORT", DEFAULT_WRITER_EFFORT)
        if effort:
            output_config["effort"] = effort  # how hard Claude reasons; lower = fewer output tokens
        client = anthropic.Anthropic(timeout=ANTHROPIC_TIMEOUT_SECONDS, max_retries=2)
        # Streamed: several scripts can run past the non-streaming output limit
        # (~3k output tokens per video).
        response = _stream_with_retries(
            client, anthropic,
            model=WRITER_MODEL,
            max_tokens=64000,
            system=_writer_system(),
            messages=[{"role": "user", "content": user}],
            output_config=output_config,
            betas=["server-side-fallback-2026-07-01"],
            # On a safety-classifier decline, re-run on Anthropic's recommended model.
            extra_body={"fallbacks": "default"},
        )
    except (anthropic.APIError, WriterNetworkError) as e:
        log.warning("Claude script writer failed (%s)", type(e).__name__)
        return None
    if response.stop_reason in ("refusal", "max_tokens"):
        log.warning("Claude script writer stopped with %s", response.stop_reason)
        return None
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        videos = json.loads(text)["videos"]
        if not isinstance(videos, list):
            raise TypeError("videos is not a list")
    except (json.JSONDecodeError, KeyError, TypeError):
        log.warning("Claude script writer returned unparseable JSON")
        return None
    log.info("Claude wrote %d scripts (%d in / %d out tokens)", len(videos),
             response.usage.input_tokens, response.usage.output_tokens)
    return videos


def _check_cards_video(video: Any, candidates: list[Story]) -> tuple[Script | None, list[str]]:
    """(script, problems) for one video of the cards writer: its shape, its word count and its evidence."""
    from . import factcheck

    try:
        script = _script_from_llm(video, candidates)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:  # schema violation
        return None, [f"malformed video ({type(exc).__name__}: {exc})"]
    if script is None:
        return None, ["the hook, beats, outro and title are all required"]
    problems = []
    if not (MIN_LLM_WORDS <= script.word_count <= MAX_LLM_WORDS):
        problems.append(f"{script.word_count} spoken words (allowed {MIN_LLM_WORDS}-{MAX_LLM_WORDS})")
    source = "\n".join(factcheck.story_text(st) for st in script.stories)
    if source:
        lines = [script.hook] + [b.say for b in script.beats] + [script.outro]
        errors, _, _ = factcheck.check_evidence(video.get("evidence"), lines, source)
        if factcheck.evidence_strict("avatar"):
            problems += errors
        elif errors:
            log.info("Cards writer: %r evidence (not enforced): %s", script.title, "; ".join(errors))
    elif factcheck.evidence_strict("avatar"):  # a video with no source cannot be checked
        problems.append("story_ids must name at least one of the stories by its [id]")
    return (None if problems else script), problems


def _cards_candidate(video: dict, script: Script):
    from . import factcheck

    lines = [script.hook] + [b.say for b in script.beats] + [script.outro]
    source = "\n".join(factcheck.story_text(st) for st in script.stories)
    _, warnings, mapping = factcheck.check_evidence(video.get("evidence"), lines, source)
    return factcheck.Candidate(title=script.title, stories=list(script.stories),
                               items=factcheck.items_for_script(script), key=(video, script),
                               evidence=mapping, evidence_warnings=warnings)


def _llm_scripts(candidates: list[Story], n_videos: int) -> list[Script] | None:
    """The avatar cards writer: one call for the day, one repair of videos that fail the checks (word count,
    evidence), then the fact check (factcheck.gate). None when Claude could not be used at all; a list (maybe
    empty) when it ran."""
    from . import factcheck

    stories = "\n\n".join(
        f"[{i}] ({s.edition} / {s.section}) {s.title}{_site(s)}\n{_trim(s.summary, WRITER_SUMMARY_CHARS)}"
        for i, s in enumerate(candidates)
    )
    user = (
        f"Write exactly {n_videos} videos from today's stories below. Order them with "
        f"the strongest video first. Reference stories by their [id].\n\n{stories}"
    )
    videos = _call_cards_writer(user)
    if videos is None:
        return None
    results = []
    for video in videos[:n_videos]:
        script, problems = _check_cards_video(video, candidates)
        results.append((video, script, problems))
    rejected = [i for i, (_, sc, _) in enumerate(results) if sc is None]
    if rejected:
        notes = "\n".join(f"- video {i + 1}:\n  " + "\n  ".join(results[i][2]) for i in rejected)
        log.info("Cards writer: %d of %d videos rejected, asking Claude to fix them once:\n%s", len(rejected),
                 len(results), notes)
        again = _call_cards_writer(user + "\n\nYour previous answer is below. The automatic checks rejected these "
                                   "videos:\n" + notes + "\n\nReturn all videos again: keep the accepted ones exactly "
                                   "as they were and rewrite the rejected ones so they pass.\n\nPrevious answer:\n"
                                   + json.dumps({"videos": videos}))
        for i in rejected:
            if again is not None and i < len(again):
                script, problems = _check_cards_video(again[i], candidates)
                results[i] = (again[i], script, problems)
    accepted = []
    for video, script, problems in results:
        if script is None:
            title = str(video.get("title", "") if isinstance(video, dict) else "") or "Untitled"
            ids = video.get("story_ids") if isinstance(video, dict) else []
            factcheck.note_drop("avatar", "validator", title,
                                [candidates[i] for i in ids or [] if isinstance(i, int) and 0 <= i < len(candidates)],
                                problems)
            continue
        accepted.append((video, script))

    def rewrite(pairs):
        prompt = (user + "\n\n" + factcheck.repair_prompt(
            f"Return exactly {len(pairs)} videos, in the order listed, each with the same story_ids.", pairs)
            + "\n\nThe videos as you wrote them:\n" + json.dumps([c.key[0] for c, _ in pairs]))

        def check(v):
            script, problems = _check_cards_video(v, candidates)
            return (_cards_candidate(v, script) if script is not None else None), problems

        return factcheck.checked_rewrites([c.key[0] for c, _ in pairs], list(_call_cards_writer(prompt) or []), check,
                                          lambda tail: _call_cards_writer(prompt + tail))

    result = factcheck.gate("avatar", [_cards_candidate(v, sc) for v, sc in accepted], rewrite)
    scripts = []
    for cand, rec in result.accepted:
        script = cand.key[1]
        script.fact_check = rec
        scripts.append(script)
    return scripts


# Hard bounds on what the writer may hand to the voice: the pace adjustment in
# video_builder covers small misses (it aims for 100-110 words); far outside
# that, the video would run past a minute or be a few seconds of nothing.
MIN_LLM_WORDS = 50
MAX_LLM_WORDS = 170


def _script_from_llm(video: dict, candidates: list[Story]) -> Script | None:
    beats = []
    for raw in video["beats"]:
        highlight = raw["highlight"] if raw["highlight"] and raw["highlight"] in raw["card"] else None
        is_stat = raw["kind"] == "stat" and raw["stat"].strip()
        beats.append(Beat(say=raw["say"], card=raw["card"], highlight=highlight,
                          kind="stat" if is_stat else "fact", stat=raw["stat"].strip() if is_stat else ""))
    if not beats or not str(video["hook"]).strip() or not str(video["outro"]).strip() or not str(video["title"]).strip():
        return None
    return Script(
        title=video["title"],
        badge=video["badge"].upper()[:14],
        hook=video["hook"],
        beats=beats,
        outro=video["outro"],
        stories=[candidates[i] for i in video["story_ids"] if 0 <= i < len(candidates)],
        post_caption=video["post_caption"].strip(),
        hashtags=[re.sub(r"[^\w]", "", h).lower() for h in video["hashtags"] if h.strip()][:5],
        writer="claude",
    )


def _is_covered(title: str, covered_norm: list[str]) -> bool:
    """Fuzzy match, not exact: the same ongoing story is often retitled across
    days (a funding round, then an acquisition, then a lawsuit), so an exact
    title comparison would let it back in. Same threshold/method as same-day
    cross-edition deduping (`_dedupe_stories`)."""
    norm = _normalize_title(title)
    return any(
        difflib.SequenceMatcher(None, norm, c).ratio() > TITLE_SIMILARITY_THRESHOLD
        for c in covered_norm
    )


def build_scripts(editions: list[Edition], n_videos: int | None = None,
                  exclude_titles: set[str] = frozenset()) -> list[Script]:
    """`exclude_titles`: story titles already covered by any earlier video
    (run_pipeline passes in all-time history, not just today's) — matched
    fuzzily, not exactly, so a reworded repeat of an already-covered story
    is still excluded.
    `n_videos` defaults to VIDEOS_PER_DAY, read here (not at import) so a
    value from .env, which run_pipeline loads after importing, takes effect."""
    if n_videos is None:
        n_videos = int(os.environ.get("VIDEOS_PER_DAY", DEFAULT_VIDEOS_PER_DAY))
    covered_norm = [_normalize_title(t) for t in exclude_titles]
    candidates = [
        s for s in _dedupe_stories(editions)
        if not _is_covered(s.title, covered_norm) and s.section.strip().lower() not in EXCLUDED_SECTIONS
    ]
    if not candidates:
        return []
    # Claude never picks marketing-advice stories anyway, so don't pay to send them.
    llm_candidates = [s for s in candidates if s.edition not in LOW_PRIORITY_EDITIONS]
    # Jev narrows/ranks the field first (if configured); the writer still
    # makes the final selection and does the actual writing either way.
    # None means Jev didn't run (not configured, or errored) — fall back to
    # the unranked list. An empty list is a real result (nothing cleared
    # Jev's bar) and must NOT fall back to the unfiltered list, or Jev's
    # rejections would silently reach the writer anyway.
    jev_filtered = _jev_rank_candidates(llm_candidates, n_videos)
    if jev_filtered is not None:
        llm_candidates = jev_filtered
        # Jev's best stories, one per news event, must reach the viewer even if a video about one fails
        # (must_cover.py): the writer covers them first and refill retries them before minor stories.
        from . import must_cover

        must_cover.set_day(llm_candidates, n_videos, importance=JEV_IMPORTANCE)
    from .explainer_builder import explainer_mode, video_style  # VIDEO_STYLE=explainer: scene plans, see explainer_writer

    if video_style() == "beat":  # the deep dive: one story per video, written by Haiku (beat_writer)
        from .avx_writer import heuristic_avx_scripts
        from .beat_writer import llm_beat_scripts

        scripts = with_refill("beat", lambda pool, n, done, notes=None: llm_beat_scripts(pool, n, done, notes),
                              llm_candidates, n_videos) if llm_candidates else None
        if scripts is not None:  # Claude ran; an empty list means every video was dropped, not a fallback
            return scripts
        return heuristic_avx_scripts(_heuristic_scripts(editions, candidates, n_videos))
    if video_style() == "avx":  # the avatar explainer: scene lists, see avx_writer
        from .avx_writer import heuristic_avx_scripts, llm_avx_scripts, middle_sequence

        def write_avx(pool, n, done, notes=None):
            return llm_avx_scripts(pool, n, avoid_shapes=tuple(middle_sequence(s.avx_scenes) for s in done
                                                                if getattr(s, "avx_scenes", None)),
                                   taken={st.title for sc in done for st in sc.stories}, notes=notes)

        scripts = with_refill("avx", write_avx, llm_candidates, n_videos) if llm_candidates else None
        if scripts is not None:  # Claude ran; an empty list means every plan was rejected, not a fallback
            return scripts
        return heuristic_avx_scripts(_heuristic_scripts(editions, candidates, n_videos))
    if explainer_mode():
        from .explainer_writer import llm_explainer_scripts, structural_explainer_scripts

        scripts = with_refill("explainer", lambda pool, n, done, notes=None: llm_explainer_scripts(pool, n),
                              llm_candidates, n_videos) if llm_candidates else None
        if scripts is not None:  # Claude ran; an empty list means every plan was rejected, not a fallback
            return scripts
        return structural_explainer_scripts(_heuristic_scripts(editions, candidates, n_videos))
    if llm_candidates:
        scripts = with_refill("avatar", lambda pool, n, done, notes=None: _llm_scripts(pool, n), llm_candidates,
                              n_videos)
        if scripts:
            return scripts
        # As before: nothing usable from Claude means rule-based scripts, tagged "heuristic", which
        # run_pipeline's FALLBACK_UPLOAD policy keeps off the channel by default.
    return _heuristic_scripts(editions, candidates, n_videos)


def with_refill(fmt: str, write, candidates: list[Story], n_videos: int) -> list[Script] | None:
    """Writes the day's videos, then replaces dropped ones: when the writer's checks (validator, editor, fact
    check) leave fewer than `n_videos`, the writer is asked again for the shortfall, at most
    FACTCHECK_REFILL_ROUNDS extra rounds. Never ships a failing video to hit the count: a day can still end short.

    Must-cover stories (must_cover.py) come first: a must-cover story whose video was dropped gets one more try,
    with the reasons it was dropped, before refill reaches for any minor story, and while a must-cover story is
    still missing refill may write up to MUST_COVER_EXTRA videos past the count. Other dropped stories are not
    retried, and a story is never written twice under two titles (same-news mates count as used).
    `write(pool, n, done, notes)` returns a list, or None when Claude could not be used (only meaningful on the
    first round); `notes` maps a retried story's title to the reasons its earlier video was dropped."""
    from . import factcheck, must_cover

    mark = factcheck.drop_mark()
    scripts = write(candidates, n_videos, [])
    if scripts is None:
        return None
    scripts = list(scripts)[:n_videos]
    rounds = 0
    cap = n_videos + must_cover.extra_videos()
    while rounds < factcheck.refill_rounds():
        drops = [d for d in factcheck.drops_since(mark) if d["stage"] != "duplicate"]
        tries: dict[str, int] = {}
        why: dict[str, list[str]] = {}
        for d in drops:  # one dropped video is one try for each story it covered (and their same-news mates)
            hit = set().union(*(must_cover.mates_of(t) for t in d["stories"])) if d["stories"] else set()
            for m in hit:
                tries[m] = tries.get(m, 0) + 1
                why.setdefault(m, []).extend(r for r in d["reasons"] if not r.startswith("still flagged"))
        retry = [s for s in must_cover.missing(scripts) if tries.get(s.title, 0) <= 1
                 and any(c.title in must_cover.mates_of(s.title) for c in candidates)]
        want = n_videos - len(scripts)
        if retry:
            want = max(want, min(len(retry), cap - len(scripts)))
        if want <= 0:
            break
        used = {st.title for sc in scripts for st in sc.stories} | must_cover.covered_titles(scripts)
        used |= {t for t, k in tries.items() if k >= 1}
        retry_titles = set().union(*(must_cover.mates_of(s.title) for s in retry)) if retry else set()
        used -= retry_titles
        must = set(must_cover.must_titles())
        pool = sorted((s for s in candidates if s.title not in used),
                      key=lambda s: 0 if s.title in retry_titles else 1 if s.title in must else 2)
        if not pool:
            log.warning("Refill (%s): no unused stories left; the day has %d of %d videos", fmt, len(scripts), n_videos)
            break
        rounds += 1
        notes = {t: why[t][:4] for t in retry_titles if why.get(t)}
        log.info("Refill (%s) round %d: asking for %d more from %d stories (%d must-cover to retry: %s)", fmt, rounds,
                 want, len(pool), len(retry), "; ".join(repr(s.title[:50]) for s in retry) or "none")
        more = write(pool, want, list(scripts), notes) if notes else write(pool, want, list(scripts))
        if more is None:
            log.warning("Refill (%s): the writer was unavailable; keeping %d of %d videos", fmt, len(scripts), n_videos)
            break
        scripts += list(more)[:want]
    drops = factcheck.drops_since(mark)
    if drops or rounds:
        log.info("Day (%s): %d of %d videos after %d refill round(s); %d dropped: %s", fmt, len(scripts), n_videos,
                 rounds, len(drops), "; ".join(f"{d['title'][:50]!r} ({d['stage']})" for d in drops))
    return scripts

if __name__ == "__main__":
    from datetime import date

    from .scraper import fetch_editions

    editions = fetch_editions(target_date=date.today())
    for script in build_scripts(editions):
        print(f"\n[{script.badge}] {script.title}  ({script.word_count} words)\n  hook: {script.hook}")
        for beat in script.beats:
            print(f"  - say: {beat.say}\n    card: {beat.card!r} (highlight={beat.highlight!r}, {beat.kind} {beat.stat})")
        print(f"  outro: {script.outro}")


def _site(story) -> str:
    """" [link: nytimes.com]": who published the linked article, so an allegation can be attributed to it."""
    from .factcheck import publisher

    site = publisher(getattr(story, "url", ""))
    return f" [link: {site}]" if site else ""
