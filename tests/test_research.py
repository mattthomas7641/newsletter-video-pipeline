"""Paywalled stories: reporting from trusted publishers (research.py) and how the deep-dive writer uses it."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from newsletter_video import beat_writer, research
from newsletter_video.script_writer import Story


def story(url="https://www.bloomberg.com/news/x"):
    return Story(edition="tech", section="", title="Amazon Angles to Take On Nvidia", url=url,
                 summary="Amazon is launching a multibillion-dollar franchise to sell homegrown AI chips.")


def cite(url, text, title="t"):
    return NS(url=url, cited_text=text, title=title)


def message(*citations):
    return NS(content=[NS(type="server_tool_use", input={"query": "q"}),
                       NS(type="text", text="facts", citations=list(citations))],
              usage=NS(input_tokens=100, output_tokens=10, server_tool_use=NS(web_search_requests=2)))


def test_only_trusted_publishers_count_and_each_passage_once():
    msg = message(cite("https://www.bloomberg.com/a", "Amazon will sell chips late in 2027."),
                  cite("https://finance.yahoo.com/b", "Retail sentiment shifted to neutral."),  # aggregator: left out
                  cite("https://www.bloomberg.com/a", "Amazon will sell chips late in 2027."),
                  cite("https://techcrunch.com/c", "Such talk is in the early stages."))
    found = research.passages(msg, list(research.TRUSTED_PUBLISHERS))
    assert [f[0] for f in found] == ["https://www.bloomberg.com/a", "https://techcrunch.com/c"]
    text = research.render(found, [("https://geekwire.com/d", "Full text here.")])
    assert "From bloomberg.com" in text and "- Such talk is in the early stages." in text
    assert "Full article from geekwire.com" in text and "yahoo" not in text


@pytest.fixture
def fake_api(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("FACTCHECK_CACHE_DIR", str(tmp_path / "articles"))
    monkeypatch.setattr(research, "_cache", {})
    monkeypatch.setattr(research, "_blocked", set())
    import anthropic

    calls = []

    class BadRequest(anthropic.BadRequestError):
        def __init__(self, msg):
            Exception.__init__(self, msg)
            self.message = msg

    class Client:
        def __init__(self, **kw):
            self.messages = self

        def create(self, **kw):
            allowed = kw["tools"][0]["allowed_domains"]
            calls.append(allowed)
            if "cnbc.com" in allowed and len(calls) == 1:
                raise BadRequest("The following domains are not accessible to our user agent: ['cnbc.com']")
            return message(cite("https://techcrunch.com/c", "Talks have started, the company says."))

    monkeypatch.setattr(anthropic, "Anthropic", Client)
    monkeypatch.setattr("newsletter_video.factcheck.fetch_article", lambda url: "")
    return calls


def test_a_publisher_search_cannot_reach_is_dropped_and_the_result_cached(fake_api):
    text = research.research(story())
    assert "Talks have started, the company says." in text
    assert len(fake_api) == 2 and "cnbc.com" not in fake_api[1]
    assert research.research(story()) == text and len(fake_api) == 2  # cached


def test_research_is_off_without_a_key_or_when_switched_off(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert research.research(story()) == ""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("BEAT_RESEARCH", "0")
    assert research.research(story()) == ""


def test_a_paywalled_story_gets_the_reporting_and_a_bare_one_is_written_short(monkeypatch):
    monkeypatch.setattr("newsletter_video.factcheck.fetch_article", lambda url: "")
    monkeypatch.setattr(research, "research", lambda s: "From techcrunch.com (t):\n- Talks have started.")
    text = beat_writer.material([story()])
    assert "REPORTING (" in text and "Talks have started." in text and not beat_writer.thin(text)
    monkeypatch.setattr(research, "research", lambda s: "")
    bare = beat_writer.material([story()])
    assert beat_writer.thin(bare) and "use only the SUMMARY" in bare


def test_talking_about_the_sources_is_sent_back():
    from tests.test_beat import chapter, good_spec

    spec = good_spec()
    spec["chapters"][2] = chapter(["The summary doesn't describe how the chips perform. " + " ".join(["word"] * 20)])
    assert any("talks about its sources" in e for e in beat_writer.validate(spec))
    ok = good_spec()
    ok["chapters"][2] = chapter(["Bloomberg reports the chips ship late in 2027, and the source code is open. " + " ".join(["word"] * 14)])
    assert not any("sources" in e for e in beat_writer.validate(ok))
