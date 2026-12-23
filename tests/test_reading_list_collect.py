"""The reading list's collectors read the sources' real response shapes, and a dead source says why.

`feed_rss.xml` is a recorded feed (trimmed to three of its items). The Hugging Face,
Hacker News and YouTube fixtures follow those services' response shapes,
including the fields this code ignores.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import urllib.error
import urllib.parse
from email.message import Message

import pytest

from console.jobs.reading_list import collect

FIXTURES = pathlib.Path(__file__).parent / "reading_list_fixtures"
SINCE, UNTIL = dt.date(2026, 11, 8), dt.date(2026, 12, 20)
HF_DAY = "2026-12-16"
RSS_URL, YT_URL = "https://feeds.example/rss.xml", "https://feeds.example/yt.xml"


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _fetch(overrides: dict[str, bytes | Exception] | None = None) -> collect.Fetch:
    overrides = overrides or {}

    def fetch(url: str) -> bytes:
        for prefix, answer in overrides.items():
            if url.startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        if url.startswith(collect.HF_API):
            return _fixture("hf_daily_papers.json") if q["date"] == HF_DAY else b"[]"
        if url.startswith(collect.HN_API):
            if q.get("restrictSearchableAttributes") == "url":
                hit = {"url": q["query"], "points": 400, "objectID": "9"} if "migrating-api" in q["query"] else None
                return json.dumps({"hits": [hit] if hit else []}).encode()
            return _fixture("hn_search.json") if q["query"] == "LLM" else b'{"hits": []}'
        return {RSS_URL: _fixture("feed_rss.xml"), YT_URL: _fixture("feed_youtube.xml")}[url]

    return fetch


def _cfg() -> collect.Record:
    return {"sources": [
        {"id": "hf", "type": "hf_daily_papers", "name": "HF", "weight": 0.8, "min_upvotes": 15, "max_items": 15},
        {"id": "hn", "type": "hn_search", "name": "HN", "kind": "post", "weight": 0.6, "min_points": 250,
         "max_items": 12, "queries": ["LLM", "agentic"]},
        {"id": "blog", "type": "feed", "name": "Blog", "kind": "post", "weight": 1.0, "url": RSS_URL},
        {"id": "yt", "type": "feed", "name": "YT", "kind": "video", "weight": 0.9, "url": YT_URL},
    ]}


def test_recorded_response_shapes_become_items() -> None:
    items, status = collect.collect_all(_cfg(), _fetch(), SINCE, UNTIL)
    assert [s["ok"] for s in status] == [True] * 4
    by_source: dict[str, list[collect.Record]] = {}
    for it in items:
        by_source.setdefault(it["source"], []).append(it)

    hf = by_source["hf"]
    assert [(p["url"], p["signals"]["hf_upvotes"]) for p in hf] == [
        ("https://arxiv.org/abs/2612.08123", 142), ("https://arxiv.org/abs/2612.08999v2", 37)]
    assert hf[0]["authors"] == "Ada Example, Ben Example"
    assert hf[0]["summary"] == "We train agents with RL from verifiable rewards over long tool-use episodes."
    assert hf[0]["published"] == dt.date(2026, 12, 15)

    hn = by_source["hn"]
    assert [(i["signals"]["hn_points"], i["source_key"]) for i in hn] == [
        (812, "hn:example.com"), (300, "hn:news.ycombinator.com")]
    assert hn[1]["url"] == "https://news.ycombinator.com/item?id=47122222"

    blog = by_source["blog"]  # only posts on or after SINCE; the first one has HN points
    assert [i["title"] for i in blog] == ["Migrating our Messages API to Rust", "Building strong safety evaluations"]
    assert blog[0]["signals"] == {"hn_points": 400, "hn_url": "https://news.ycombinator.com/item?id=9"}
    assert blog[1]["signals"] == {}

    (video,) = by_source["yt"]  # the /shorts/ clip is dropped
    assert video["signals"] == {"yt_views": 250311}
    assert video["authors"] == "Example Channel"
    assert video["summary"] == "Byte-pair encoding, & why it matters."
    assert video["source_weight"] == 0.9


@pytest.mark.parametrize(("prefix", "answer", "reason"), [
    (RSS_URL, OSError("connection refused"), "OSError"),
    (RSS_URL, urllib.error.HTTPError(RSS_URL, 404, "Not Found", Message(), None), "HTTPError: status 404"),
    (RSS_URL, b"<html><body>Not Found</body>", "ParseError"),
    (RSS_URL, b"<?xml version='1.0'?><rss version='2.0'><channel><title>x</title></channel></rss>",
     "answered with no entries"),
    (collect.HF_API, b'{"error": "Invalid date"}', "answered dict, not a list"),
    (collect.HN_API, b'{"message": "rate limited"}', "without a hits list"),
])
def test_a_dead_source_fails_with_its_reason_not_an_empty_success(
        prefix: str, answer: bytes | Exception, reason: str) -> None:
    items, status = collect.collect_all(_cfg(), _fetch({prefix: answer}), SINCE, UNTIL)
    failed = [s for s in status if not s["ok"]]
    assert len(failed) >= 1
    assert all(reason in s["error"] and s["items"] == 0 for s in failed)
    assert {s["source"] for s in failed}.isdisjoint({it["source"] for it in items})
    assert any(s["ok"] for s in status)  # the other sources still deliver
