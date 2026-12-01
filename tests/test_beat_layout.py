"""The deep-dive template keeps every text inside its box (tools/beat_layout_audit.py in headless Chrome).
Skipped where Chrome or puppeteer is missing (the cloud image); run on a Mac with any hyperframes render done."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_beat import chapter, good_spec

ROOT = Path(__file__).resolve().parents[1]
CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


@pytest.mark.skipif(not shutil.which("node") or not CHROME.exists() or not (Path.home() / ".npm/_npx").exists(),
                    reason="needs node, Chrome and puppeteer")
def test_long_values_headlines_and_questions_stay_in_their_boxes(tmp_path):
    spec = good_spec()
    spec["chapters"][1] = chapter(
        ["Amazon spent seventy-five billion dollars on chips and data centers in a single quarter, and investors noticed right away."],
        visual="numbers", items=[
            {"label": "Proposed wait before a more capable model", "value": "sixty to ninety days",
             "detail": "Before a more capable model can help improve future models", "cue": "Amazon"},
            {"label": "Who built the engine", "value": "A handful of engineers",
             "detail": "Amazon employees, with AI agents' help, over many months", "cue": "billion"},
            {"label": "Market value", "value": "$1.8 trillion", "detail": "roughly, as of this week", "cue": "quarter"}])
    spec["chapters"][2] = chapter(["The board has no succession plan."], visual="timeline", items=[
        {"label": "House committee closed-door session", "value": "Tuesday", "detail": "closed door", "cue": "board"},
        {"label": "Senate Banking public session", "value": "Thursday", "detail": "public", "cue": "succession"},
        {"label": "Quick Docs broad release for everyone", "value": "December", "detail": "", "cue": "plan"},
        {"label": "Sheets and Slides preview", "value": "January", "detail": "", "cue": "has"}])
    spec["ending_question"] = ("What would convince you that waiting before training a much stronger AI model "
                               "is actually worth the cost to everyone involved?")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"stories": ["A story"], "scene_plan": {"style": "beat", "spec": spec}}))
    out = subprocess.run([sys.executable, str(ROOT / "tools/beat_layout_audit.py"), str(plan)],
                         capture_output=True, text=True, timeout=240)
    assert out.returncode == 0, out.stdout + out.stderr
