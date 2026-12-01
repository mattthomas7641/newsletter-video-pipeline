"""Renders a deep dive (beat_writer.py) with the hf_template_beat composition.

The writer's plan (chapters, each with its spoken sentences, emphasis words, a visual and a card) becomes the template's
payload: every sentence is voiced on its own, words are aligned, and each headline word, visual item, card, pose
change and blink is placed on the word it belongs to. A cue word the writer named but that is not spoken falls back to
a time inside its chapter, so a loose cue never breaks a video.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("newsletter_video")

TEMPLATE_DIR = Path(__file__).resolve().parent / "hf_template_beat"
MAX_SECONDS = 58.0  # a Short stays under a minute: a longer narration is re-voiced a little faster
TAIL = 1.4  # hold on the ending (the comment box) after the last word
REVOICE_TRIES = 3  # re-voices allowed to bring a long narration under MAX_SECONDS
THEMES = ("dark", "lav", "white", "cream", "lav", "blue", "white")
POSE_ORDER = ("present", "point_l", "think", "present_l", "shrug", "point", "think_l")
CTA = "Let me know in the comments below."


def norm(word: str) -> str:
    return re.sub(r"[^a-z0-9%#+×/-]", "", str(word).lower())


def _source(stories) -> str:
    hosts = []
    for s in stories or []:
        host = urlparse(getattr(s, "url", "") or "").netloc.replace("www.", "")
        if host and host not in hosts:
            hosts.append(host)
    return " · ".join(hosts[:2]) or "the newsletter"


def _mark(sentence: str, emphasis: list[str]) -> list[dict]:
    """Display tokens for one spoken sentence: {d: word as shown, em: highlighted}."""
    targets = {norm(e) for e in emphasis or [] for e in str(e).split() if norm(e)}
    return [{"d": w, "em": norm(w) in targets and bool(norm(w))} for w in sentence.split()]


def _clip(text, n: int) -> str:
    """At most `n` characters, cut at a word (the template shrinks text to fit; this only stops runaway strings)."""
    text = " ".join(str(text or "").split())
    if len(text) <= n:
        return text
    cut = text[:n + 1].rsplit(" ", 1)[0]
    return (cut if cut and len(cut) >= n // 2 else text[:n]).rstrip(" ,;:-")


def _chip(value, k: int) -> str:
    """The row's badge: the value's leading figure when it is short ("97%", "$1.8", "800+"), else the row number."""
    m = re.match(r"[$€£]?\d+(?:\.\d+)?[%+x]?", str(value or "").strip())
    return m.group(0) if m and len(m.group(0)) <= 4 else str(k + 1)


def _number(text: str) -> float | None:
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(text).replace(",", ""))
    return float(m.group(0)) if m else None


def views_for(ch: dict) -> list[dict]:
    """The window's view for one chapter of the writer's plan (cue words stay as `*_cue`, resolved later)."""
    items = [i for i in ch.get("items") or [] if isinstance(i, dict)]
    kind = ch.get("visual")
    if kind == "quote" and ch.get("quote"):
        return [{"type": "quote", "text": "“" + ch["quote"].strip().strip('"“”') + "”", "by": ch.get("quote_by", "")}]
    if kind == "share" and items:
        it = items[0]
        pct = max(0.0, min(100.0, _number(it.get("value")) or 0.0))
        return [{"type": "donut", "pct": pct, "label": it.get("label") or it.get("value", ""), "caption": it.get("detail", ""),
                 "fillAt_cue": it.get("cue") or ""}]
    if kind == "timeline" and len(items) >= 2:
        return [{"type": "timeline", "nodes": [{"title": i.get("label", ""), "sub": " · ".join(x for x in (i.get("value"), i.get("detail")) if x),
                                                "at_cue": i.get("cue") or ""} for i in items[:4]]}]
    if kind == "compare" and len(items) >= 2:
        return [{"type": "cards", "cards": [{"head": _clip((i.get("label") or "").upper(), 32), "title": i.get("value") or i.get("label", ""),
                                             "lines": [i["detail"]] if i.get("detail") else [], "at_cue": i.get("cue") or "",
                                             "hotAt_cue": (i.get("cue") or "") if k == len(items[:3]) - 1 else None}
                                            for k, i in enumerate(items[:3])]}]
    if kind == "numbers" and items:
        nums = [abs(_number(i.get("value")) or 0) for i in items[:3]]
        top = max(nums) or 1
        return [{"type": "rows", "rows": [{"chip": _chip(i.get("value"), k), "name": _clip(i.get("label", ""), 60),
                                           "sub": _clip(i.get("detail", ""), 60), "pct": round(100 * n / top) if n else 100,
                                           "text": _clip(i.get("value", ""), 30), "hot": True, "at_cue": i.get("cue") or ""}
                                          for k, (i, n) in enumerate(zip(items[:3], nums))]}]
    rows = [{"check": True, "text": _clip(i.get("label") or i.get("value") or "", 56), "at_cue": i.get("cue") or ""} for i in items[:4]]
    if not rows:  # a chapter with no usable items: its label as the one line
        rows = [{"check": True, "text": _clip(ch.get("label", ""), 56), "at_cue": ""}]
    return [{"type": "rows", "rows": rows}]


def props_for(ch: dict) -> list[dict]:
    text = str(ch.get("prop_text") or "").strip()
    if ch.get("prop") == "big" and text:
        size = 230 if len(text) <= 3 else 180 if len(text) <= 5 else 140
        return [{"type": "big", "text": _clip(text, 10), "at_cue": ch.get("prop_cue") or "", "y": 130, "size": size}]
    if ch.get("prop") == "pill" and text:
        return [{"type": "pill", "text": _clip(text, 32), "at_cue": ch.get("prop_cue") or "", "y": 70, "rot": -3,
                 "size": 42 if len(text) <= 14 else 34}]
    return []


def build_payload(spec: dict, stories, per_line: list[list[tuple[str, float]]], sentences: list[tuple[int, list[dict]]],
                  length: float, avatar: dict) -> dict:
    """Pure: the template's `story` variable from the plan, the voiced word times and the narrator's poses."""
    chapters = spec["chapters"]
    n = len(chapters)
    duration = round(length + TAIL, 3)
    out, all_words, strong, actions, marks, moves = [], [], [], [], [], []
    pose_i = 0
    source = _source(stories)
    for ci in range(n + 1):  # the last one is the ending
        lines = [(toks, words) for (c, toks), words in zip(sentences, per_line) if c == ci]
        words = [w for _, ws in lines for w in ws]
        if not words:
            continue
        base = len(all_words)
        all_words += [t for _, t in words]
        start = 0.0 if ci == 0 else round(words[0][1] - 0.3, 3)
        span = max(0.6, (words[-1][1] - start))

        def find(c, after=0, _w=words):
            target = norm(c)
            if not target:
                return None
            for test in (lambda w: w == target, lambda w: w.startswith(target)):
                for k in range(after, len(_w)):
                    if test(norm(_w[k][0])):
                        return k
            return None

        fallback = iter([0.35, 0.8, 1.25, 1.7, 2.15, 2.6])

        def when(c, _w=words):
            m = re.match(r"^(.*?)\+([0-9.]+)$", str(c or ""))
            word, extra = (m.group(1), float(m.group(2))) if m else (c, 0.0)
            k = find(word)
            if k is None:  # the writer named a word that is not spoken: place it inside the chapter instead
                return round(start + min(span * 0.8, next(fallback, 1.0)) + extra, 3)
            return round(max(start + 0.05, _w[k][1] - 0.06) + extra, 3)

        def resolve(o):
            if isinstance(o, dict):
                res = {}
                for key, val in o.items():
                    if key.endswith("_cue"):
                        if val is not None:
                            res[key[:-4]] = when(val)
                    else:
                        res[key] = resolve(val)
                return res
            return [resolve(x) for x in o] if isinstance(o, list) else o

        # headline: a phrase per clause, never across a sentence; the ending shows only its question
        phrases, pos = [], 0
        small = {"the", "a", "an", "to", "of", "for", "and", "but", "or", "in", "on", "at", "with", "its", "his", "her",
                 "their", "that", "this", "by", "from", "as", "is", "was", "into", "than"}
        for toks, ws in lines:
            cur, chars = [], 0
            for ti, tok in enumerate(toks):
                k = find(tok["d"], pos)
                if k is None:
                    k = min(pos, len(words) - 1)
                pos = k + 1
                cur.append({"d": tok["d"], "t": words[k][1], "em": tok["em"]})
                chars += len(tok["d"]) + 1
                if tok["em"]:
                    strong.append(base + k)
                left = len(toks) - ti - 1
                clause = tok["d"][-1] in ",:;" and len(cur) >= 3 and left >= 3
                full = (len(cur) >= 7 or chars >= 38) and left >= 3
                if clause or full:
                    carry = []
                    while full and not clause and len(cur) > 3 and cur[-1]["d"].lower().strip(",") in small:
                        carry.insert(0, cur.pop())
                    phrases.append({"tokens": cur})
                    cur, chars = carry, sum(len(x["d"]) + 1 for x in carry)
            if cur:
                phrases.append({"tokens": cur})
        is_end = ci == n
        if is_end:
            flat = [t for ph in phrases for t in ph["tokens"]]
            q = next((k for k, t in enumerate(flat) if t["d"].endswith("?")), len(flat) - 1)
            phrases = [{"tokens": flat[:q + 1]}]
        for a, b in zip(phrases, phrases[1:]):
            a["end"] = round(b["tokens"][0]["t"] - 0.05, 3)

        if is_end:
            box_at = when("Let")
            o = {"index": ci, "prefix": "//", "label": "your turn", "theme": "dark", "counter": ["YOUR", "TURN"], "start": start,
                 "phrases": phrases, "outro": True, "props": [], "box": "Add a comment…", "boxAt": box_at, "follow": "comment below ↓"}
            for pi, ph in enumerate(phrases):
                actions.append({"at": round(max(start + 0.02, ph["tokens"][0]["t"] - 0.06), 3), "pose": avatar["pose"](("point", "present_l")[pi % 2])})
            moves.append({"at": round(start + 0.02, 3), "x": -150, "y": -70, "scale": 1.12})
            out.append(o)
            continue
        ch = chapters[ci]
        o = {"index": ci, "label": str(ch.get("label") or "")[:30].lower(), "theme": THEMES[ci % len(THEMES)],
             "counter": ["PART", f"{ci + 1}/{n}"], "start": start, "phrases": phrases, "outro": False,
             "props": resolve(props_for(ch))}
        o["window"] = {"title": source if ci == 0 else str(ch.get("label") or "")[:40], "tag": f"{ci + 1}/{n}",
                       "tagAt": round(start + 0.3, 3), "views": resolve(views_for(ch))}
        for pi, ph in enumerate(phrases):
            at = 0.0 if (ci == 0 and pi == 0) else max(start + 0.02, ph["tokens"][0]["t"] - 0.06)
            actions.append({"at": round(at, 3), "pose": avatar["pose"](POSE_ORDER[pose_i % len(POSE_ORDER)])})
            pose_i += 1
        big = [p for p in o["props"] if p.get("type") == "big"]
        if big:
            marks.append({"at": round(big[0]["at"] + 0.1, 3), "text": "!", "hold": 1.0})
        if ci:
            moves.append({"at": round(start + 0.02, 3), "x": (-12, 6, -8, 0, 8)[ci % 5], "scale": (1.04, 1.0, 1.05, 1.02, 1.03)[ci % 5]})
        out.append(o)
    for a, b in zip(out, out[1:]):
        a["end"] = b["start"]
    if out:
        out[-1]["end"] = duration
    actions.sort(key=lambda x: x["at"])
    pose_times = [a["at"] for a in actions]
    blinks, t, gaps, g = [], 1.7, (2.9, 3.6, 2.3, 4.0, 3.1), 0
    while avatar["poses"] and any(p.get("eyes") for p in avatar["poses"]) and t < duration - 0.6:
        while any(abs(t - p) < 0.25 for p in pose_times):
            t += 0.3
        blinks.append(round(t, 3))
        t += gaps[g % len(gaps)]
        g += 1
    first = actions[0]["pose"] if actions else 0
    return {"duration": duration, "chapters": out,
            "avatar": {"poses": avatar["poses"], "first": first, "actions": actions[1:], "marks": marks, "moves": moves,
                       "words": all_words, "strong": strong, "blinks": blinks}}


def avatar_assets(assets: Path) -> dict:
    """The narrator's drawings as assets/pose-N.png, each also mirrored; a pose lookup by role ("point", "think_l"…);
    eyelids and head alignment where the template knows this narrator's drawings (hf_template_beat/eyes.json)."""
    from .characters import active, default_roles
    from .video_builder import character_image, character_pose_roles, character_poses

    main = character_image()
    files = ([main] if main else []) + list(character_poses())
    if not files:
        from PIL import Image

        Image.new("RGBA", (4, 4), (0, 0, 0, 0)).save(assets / "pose-1.png")
        return {"poses": [{"src": "pose-1.png", "flip": False, "eyes": []}], "pose": lambda role: 0}
    roles = character_pose_roles()
    if len(roles) != len(files):
        roles = default_roles(len(files))
    char = active()
    eyes_all = json.loads((TEMPLATE_DIR / "eyes.json").read_text()).get((getattr(char, "slug", "") or getattr(char, "name", "")).lower(), {})
    from PIL import Image

    W, H = Image.open(files[0]).size
    anchor = None
    poses = []
    for flip in (False, True):
        for k, f in enumerate(files):
            name = f"pose-{k + 1}.png"
            if not flip:
                shutil.copy(f, assets / name)
            eyes = eyes_all.get(Path(f).name) or []
            entry = {"src": name, "flip": flip, "dx": 0, "dy": 0, "eyes": []}
            if len(eyes) == 2:
                mx, my = (eyes[0]["cx"] + eyes[1]["cx"]) / 2, (eyes[1]["cy"] + eyes[0]["cy"]) / 2
                if anchor is None:
                    anchor = (mx, my)
                entry["dx"] = round((anchor[0] - ((W - mx) if flip else mx)) / W * 100, 3)
                entry["dy"] = round((anchor[1] - my) / H * 100, 3)
                entry["eyes"] = [{"x": round(e["cx"] / W * 100, 3), "y": round(e["cy"] / H * 100, 3),
                                  "w": round((e["w"] + 16) / W * 100, 3), "h": round((e["h"] + 9) / H * 100, 3),
                                  "skin": e["skin"], "rot": 0 if k == 0 else -14} for e in eyes]
            poses.append(entry)
    n = len(files)

    def pose(role: str) -> int:
        left = role.endswith("_l")
        base = role[:-2] if left else role
        idx = roles.index(base) if base in roles else 0
        return idx + (n if left else 0)

    return {"poses": poses, "pose": pose}


def _set_duration(work_dir: Path, seconds: float) -> None:
    """Fixes the video's length on the root. Without it the renderer runs to the end of the longest animation: the
    narrator's idle sway and the comment-box cursor loop past the voice, which made 2026-12-01's test videos about 3s
    longer than planned (60.5s instead of 58)."""
    index = work_dir / "index.html"
    html = index.read_text()
    root = '<div id="root" data-composition-id="main" data-start="0"'
    if root not in html:
        raise RuntimeError("deep-dive template: root element not found")
    index.write_text(html.replace(root, f'{root} data-duration="{seconds:.3f}"', 1))


def build_beat(spec: dict, stories, out_path: Path, work_dir: Path, *, render_video: bool = True, crf: str = "20",
               audio_out: Path | None = None, log_path: Path | None = None) -> dict:
    """Voices the plan (a sentence at a time), builds the payload and renders. Returns timing info."""
    from .avx_builder import _voice_scenes, inject_default, render
    from .video_builder import _pad_audio

    if work_dir.exists():
        shutil.rmtree(work_dir)
    shutil.copytree(TEMPLATE_DIR, work_dir, ignore=shutil.ignore_patterns("renders", "snapshots", "node_modules", ".hyperframes", "eyes.json"))
    assets = work_dir / "assets"
    assets.mkdir(exist_ok=True)
    chapters = spec["chapters"]
    scenes, sentences = [], []
    for ci, ch in enumerate(chapters):
        lines = [str(s).strip() for s in ch.get("say") or [] if str(s).strip()]
        for si, line in enumerate(lines):
            sentences.append((ci, _mark(line, ch.get("emphasis") or [])))
            scenes.append({"say": line, "pause_after": 0.45 if si + 1 == len(lines) else 0.3})
    ending = str(spec.get("ending_question", "")).strip()
    ending_line = f"{ending} {CTA}" if CTA.lower() not in ending.lower() else ending
    sentences.append((len(chapters), _mark(ending_line, [])))
    scenes.append({"say": ending_line, "pause_after": 0.0})
    raw = work_dir / "voice_raw.wav"
    per_line, length = _voice_scenes(scenes, raw, work_dir, None)
    if length > MAX_SECONDS - TAIL:
        from .tts import base_speed
        from .video_builder import MAX_SPEED

        # Kokoro's speed setting does not shorten the audio in proportion (and the pauses
        # don't shrink), so re-voice until it fits, aiming a second under the limit.
        # The even-pacing pass can slow sentences back down at a higher speed, so keep the shortest take.
        speed, best = base_speed(), (length, base_speed())
        for _ in range(REVOICE_TRIES):
            if length <= MAX_SECONDS - TAIL or speed >= MAX_SPEED:
                break
            speed = min(speed * length / (MAX_SECONDS - TAIL - 1.0), MAX_SPEED)
            log.info("Deep dive: %.1fs of narration, re-voicing at speed %.2f", length, speed)
            per_line, length = _voice_scenes(scenes, raw, work_dir, speed)
            if length < best[0]:
                best = (length, speed)
        if length > best[0] + 0.05:  # the last take came out longer than an earlier one: voice the best again
            per_line, length = _voice_scenes(scenes, raw, work_dir, best[1])
        log.info("Deep dive: %.1fs of narration at speed %.2f", length, best[1] if length <= best[0] + 0.05 else speed)
        if length > MAX_SECONDS - TAIL:
            log.warning("Deep dive: still %.1fs of narration (over %.0fs)", length, MAX_SECONDS)
    if audio_out is not None:
        audio_out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(raw, audio_out)
    avatar = avatar_assets(assets)
    payload = build_payload(spec, stories, per_line, sentences, length, avatar)
    _pad_audio(raw, assets / "voice.wav", TAIL)
    _set_duration(work_dir, payload["duration"])
    variables = work_dir / "story.json"
    variables.write_text(json.dumps({"story": json.dumps(payload)}))
    info = {"duration": payload["duration"], "payload": payload}
    if not render_video:
        inject_default(work_dir, payload)
        return info
    out_path.parent.mkdir(parents=True, exist_ok=True)
    render(work_dir, variables, out_path, log_path or out_path.with_suffix(".render.log"), crf=crf)
    return info


def hook_time(payload: dict) -> float | None:
    """When the first chapter's headline is fully on screen (the thumbnail frame)."""
    chs = payload.get("chapters") or []
    if not chs or not chs[0].get("phrases"):
        return None
    first = chs[0]["phrases"][0]
    t = max(tok["t"] for tok in first["tokens"]) + 0.6
    return round(min(t, first.get("end", t + 1) - 0.1), 3)


def build_beat_short(script, out_path: Path, audio_path: Path, kicker: str = "", seed: str = "beat") -> Path:
    """video_builder.build_short's counterpart for the deep dive (numbering, sidecar and status stay the caller's)."""
    from .beat_writer import spec_for
    from .thumbnails import remember
    from .video_builder import RENDER_CRF

    spec = spec_for(script)
    work_dir = audio_path.parent.parent / "_hf_work_beat"
    log.info("Deep dive: rendering %r (%d chapters)", getattr(script, "title", "?"), len(spec["chapters"]))
    info = build_beat(spec, getattr(script, "stories", []), out_path, work_dir, crf=RENDER_CRF, audio_out=audio_path,
                      log_path=audio_path.with_suffix(".render.log"))
    remember(out_path, lambda: hook_time(info["payload"]), "beat")
    return out_path
