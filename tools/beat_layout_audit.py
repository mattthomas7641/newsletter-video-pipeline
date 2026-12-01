"""Checks the deep-dive template for text that runs out of its box or overlaps other text.

For each saved deep-dive plan (output/<date>/*.json with a beat scene_plan) it builds the video's screens with
evenly spaced fake word times (layout does not depend on the voice), opens them in headless Chrome and, at the end
of every chapter, measures every text element. Prints one line per problem; exits 1 if any were found.

    python tools/beat_layout_audit.py output/2026-12-01/*.json
    python tools/beat_layout_audit.py --spec some_plan.json     # a bare spec, for tests
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from newsletter_video import beat_builder  # noqa: E402
from newsletter_video.avx_builder import inject_default  # noqa: E402
from newsletter_video.script_writer import Story  # noqa: E402

PROBE = Path(__file__).with_name("beat_layout_probe.cjs")


def fake_voice(spec: dict) -> tuple[list, list, float]:
    """The sentences and per-line word times build_beat would get, at an even 0.36s a word."""
    sentences, per_line, t = [], [], 0.2
    for ci, ch in enumerate(spec["chapters"]):
        lines = [str(s).strip() for s in ch.get("say") or [] if str(s).strip()]
        for si, line in enumerate(lines):
            sentences.append((ci, beat_builder._mark(line, ch.get("emphasis") or [])))
            words = []
            for w in line.split():
                words.append((w, round(t, 3)))
                t += 0.36
            per_line.append(words)
            t += 0.45 if si + 1 == len(lines) else 0.3
    ending = str(spec.get("ending_question", "")).strip()
    line = f"{ending} {beat_builder.CTA}" if beat_builder.CTA.lower() not in ending.lower() else ending
    sentences.append((len(spec["chapters"]), beat_builder._mark(line, [])))
    words = []
    for w in line.split():
        words.append((w, round(t, 3)))
        t += 0.36
    per_line.append(words)
    return sentences, per_line, t


def build(spec: dict, stories: list[Story], work: Path) -> dict:
    shutil.copytree(beat_builder.TEMPLATE_DIR, work, ignore=shutil.ignore_patterns("renders", "snapshots", "node_modules", ".hyperframes"))
    assets = work / "assets"
    assets.mkdir(exist_ok=True)
    sentences, per_line, length = fake_voice(spec)
    payload = beat_builder.build_payload(spec, stories, per_line, sentences, length, beat_builder.avatar_assets(assets))
    inject_default(work, payload)
    return payload


def load(path: Path) -> tuple[str, dict, list[Story]] | None:
    d = json.loads(path.read_text())
    plan = d.get("scene_plan") or d
    spec = plan.get("spec") if isinstance(plan, dict) and plan.get("style") == "beat" else (d if "chapters" in d else None)
    if not spec:
        return None
    stories = [Story(edition="", section="", title=str(t), summary="", url="") for t in d.get("stories") or []]
    return path.stem, spec, stories


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("plans", nargs="+", type=Path)
    args = ap.parse_args()
    jobs = [j for j in (load(p) for p in args.plans) if j]
    if not jobs:
        print("no deep-dive plans found")
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="beat_audit_"))
    pages = []
    for name, spec, stories in jobs:
        work = tmp / name
        payload = build(spec, stories, work)
        pages.append({"name": name, "index": str(work / "index.html"),
                      "times": [round(c["end"] - 0.05, 2) for c in payload["chapters"]],
                      "labels": [c.get("label", "") for c in payload["chapters"]]})
    (tmp / "pages.json").write_text(json.dumps(pages))
    out = subprocess.run(["node", str(PROBE), str(tmp / "pages.json")], capture_output=True, text=True)
    if out.returncode not in (0, 1):
        print(out.stdout, out.stderr)
        return 2
    print(out.stdout.strip() or "no layout problems")
    shutil.rmtree(tmp, ignore_errors=True)
    return out.returncode


if __name__ == "__main__":
    raise SystemExit(main())
