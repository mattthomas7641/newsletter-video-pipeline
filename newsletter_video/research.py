"""Reporting on a paywalled story from trusted publishers.

When a story's linked article can't be read (a paywall, a block), the writer used to have only the newsletter's
one- or two-sentence summary, and padded the video with what the summary did not say (2026-12-01: Bloomberg's
Amazon chip story, "The summary doesn't describe how the chips perform."). Now one Claude call with web search,
limited to TRUSTED_PUBLISHERS, looks for the same news, including the original publisher's own page, and lists its
facts. The writer gets the passages the search results actually contain, word for word (the API's citations), each
with its publisher, never the model's own paraphrase. Readable articles it found are added in full.

About 3 cents a story (2 to 4 searches plus ~20k Haiku input tokens). Cached per story on disk.

Switches: BEAT_RESEARCH=0 (off), BEAT_RESEARCH_MODEL (default: the deep-dive writer model), BEAT_RESEARCH_SEARCHES
(default 4), BEAT_RESEARCH_DOMAINS (comma-separated, replaces the list).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from datetime import date
from urllib.parse import urlparse

log = logging.getLogger("newsletter_video")

# Established newsrooms with editors, plus companies' own newsrooms (a primary source for their announcements).
# Left out: sites Claude's search can't reach (Reuters, AP, The Verge, NYT, WSJ, FT, Wired, Ars Technica, BBC,
# Guardian, Business Insider, ZDNet, Barron's, MarketWatch: the API refuses them), and aggregators that mix in
# unvetted posts (Yahoo Finance syndicates Stocktwits and 24/7 Wall St., Seeking Alpha, Investing.com).
TRUSTED_PUBLISHERS = (
    "bloomberg.com", "cnbc.com", "techcrunch.com", "axios.com", "theinformation.com", "semafor.com",
    "washingtonpost.com", "cnn.com", "nbcnews.com", "fortune.com", "geekwire.com", "theregister.com",
    "engadget.com", "venturebeat.com", "404media.co", "tomshardware.com", "siliconangle.com",
    "datacenterdynamics.com", "platformer.news", "statnews.com", "npr.org",
    "time.com", "nature.com", "science.org", "technologyreview.com",
    "aboutamazon.com", "blog.google", "openai.com", "anthropic.com", "nvidianews.nvidia.com", "news.microsoft.com",
    "apple.com", "about.fb.com", "x.ai", "deepmind.google", "mistral.ai", "huggingface.co",
)
MAX_PASSAGES = 14
FULL_ARTICLES = 2  # readable articles from other publishers added in full

SYSTEM = """You research one news story for a short news video. The original article is paywalled. Search for this
same news (the original publisher's page counts), then list its key facts: what happened, who, numbers, dates,
direct quotes and the context reporters give. Then, under "Background:", earlier reporting on the same plan or
dispute (what was said or done before, with its date). One short sentence per fact, each backed by a search result.
Leave out different news, even about the same company. If nothing reports this news, say so in one sentence."""

_cache: dict[str, str] = {}
_lock = threading.Lock()
_blocked: set[str] = set()  # domains the search API refused this run


def _flag(name: str, default: bool = True) -> bool:
    v = os.environ.get(name, "").strip().lower()
    return default if not v else v not in ("0", "false", "no", "off")


def domains() -> list[str]:
    given = [d.strip().lower() for d in os.environ.get("BEAT_RESEARCH_DOMAINS", "").split(",") if d.strip()]
    return [d for d in (given or list(TRUSTED_PUBLISHERS)) if d not in _blocked]


def _host(url: str) -> str:
    return urlparse(url or "").netloc.lower().removeprefix("www.")


def trusted(url: str, allowed: list[str] | None = None) -> bool:
    host = _host(url)
    return any(host == d or host.endswith("." + d) for d in (allowed or domains()))


def _cache_path(story):
    from .factcheck import cache_dir

    key = hashlib.sha1(f"{story.title}|{getattr(story, 'url', '')}".encode()).hexdigest()[:20]
    return cache_dir().parent / "research" / f"{key}.json"


def _call(client, anthropic, model: str, prompt: str):
    """The search call; a domain the API can't reach is dropped and the call made again (once per run)."""
    for _ in range(3):
        try:
            return client.messages.create(
                model=model, max_tokens=4000, system=SYSTEM, messages=[{"role": "user", "content": prompt}],
                tools=[{"type": "web_search_20250305", "name": "web_search", "allowed_domains": domains(),
                        "max_uses": int(os.environ.get("BEAT_RESEARCH_SEARCHES", "4") or 4)}])
        except anthropic.BadRequestError as exc:
            msg = str(getattr(exc, "message", exc))
            if "not accessible" not in msg:
                raise
            bad = {d for d in re.findall(r"'([a-z0-9.-]+\.[a-z]{2,})'", msg.split("user agent:")[-1])}
            if not bad:
                raise
            log.info("Research: search can't reach %s; leaving them out", ", ".join(sorted(bad)))
            _blocked.update(bad)
    return None


def passages(message, allowed: list[str]) -> list[tuple[str, str, str]]:
    """(url, title, cited text) for every citation to a trusted page, in order, without repeats."""
    out, seen = [], set()
    for block in getattr(message, "content", []) or []:
        if getattr(block, "type", "") != "text":
            continue
        for c in getattr(block, "citations", None) or []:
            url, text = getattr(c, "url", "") or "", " ".join(str(getattr(c, "cited_text", "") or "").split())
            if not text or not trusted(url, allowed) or (url, text) in seen:
                continue
            seen.add((url, text))
            out.append((url, str(getattr(c, "title", "") or ""), text))
    return out


def render(found: list[tuple[str, str, str]], articles: list[tuple[str, str]]) -> str:
    lines, last = [], None
    for url, title, text in found[:MAX_PASSAGES]:
        if url != last:
            lines.append(f"\nFrom {_host(url)}{f' ({title})' if title else ''}:")
            last = url
        lines.append(f"- {text}")
    for url, text in articles:
        lines.append(f"\nFull article from {_host(url)} ({url}):\n{text}")
    return "\n".join(lines).strip()


def research(story) -> str:
    """Word-for-word reporting on `story` from trusted publishers, or "" (off, nothing found, or any failure)."""
    if not _flag("BEAT_RESEARCH") or not os.environ.get("ANTHROPIC_API_KEY"):
        return ""
    key = f"{story.title}|{getattr(story, 'url', '')}"
    with _lock:
        if key in _cache:
            return _cache[key]
    path = _cache_path(story)
    try:
        text = str(json.loads(path.read_text()).get("text", ""))
        with _lock:
            _cache[key] = text
        return text
    except (OSError, ValueError, AttributeError):
        pass
    text = ""
    try:
        import anthropic

        from .beat_writer import writer_model
        from .factcheck import fetch_article

        model = os.environ.get("BEAT_RESEARCH_MODEL", "").strip() or writer_model()
        prompt = (f"Today is {date.today().isoformat()}.\nNews item: {story.title}\nNewsletter summary: {story.summary}\n"
                  f"Original article (paywalled): {getattr(story, 'url', '') or 'unknown'}")
        client = anthropic.Anthropic(timeout=120, max_retries=2)
        msg = _call(client, anthropic, model, prompt)
        if msg is not None:
            allowed = domains()
            found = passages(msg, allowed)
            own = _host(getattr(story, "url", ""))
            articles = []
            for url in dict.fromkeys(u for u, _, _ in found):
                if len(articles) >= FULL_ARTICLES or _host(url) == own:
                    continue
                full = fetch_article(url)
                if full:
                    articles.append((url, full))
            text = render(found, articles)
            searches = getattr(getattr(msg.usage, "server_tool_use", None), "web_search_requests", 0)
            log.info("Research: %r: %d passages from %d publishers, %d full articles (%d searches, %d in / %d out tokens)",
                     story.title[:60], len(found), len({_host(u) for u, _, _ in found}), len(articles), searches,
                     msg.usage.input_tokens, msg.usage.output_tokens)
    except Exception as exc:  # noqa: BLE001 - research never breaks a run; the story keeps its summary
        log.warning("Research failed for %r (%s: %s)", story.title[:60], type(exc).__name__, exc)
        return ""
    with _lock:
        _cache[key] = text
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"title": story.title, "text": text}))
    except OSError:
        pass
    return text
