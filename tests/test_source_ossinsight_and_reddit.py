from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import yaml

from cerebro.sources import ossinsight, reddit


class DummyResp:
    def __init__(self, status_code=200, *, content=b"", payload=None, headers=None):
        self.status_code = status_code
        self.content = content
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload


def _atom(title: str, link: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        f'<entry><title>{title}</title><link href="{link}"/>'
        "<published>2026-12-21T00:00:00+00:00</published></entry></feed>"
    ).encode("utf-8")


def test_ossinsight_410_gone_short_circuits_and_warns(monkeypatch, caplog):
    calls = 0

    def fake_get(url, **kw):
        nonlocal calls
        calls += 1
        return DummyResp(410, payload={"error": "gone"})

    monkeypatch.setattr(ossinsight, "http_get", fake_get)
    with caplog.at_level(logging.WARNING, logger=ossinsight.log.name):
        out = ossinsight.fetch(
            {"period": ["past_24_hours", "past_week"], "languages": ["All", "Python"]},
            SimpleNamespace(),
        )

    assert out == []
    assert calls == 1  # bailed immediately on first 410 instead of looping 4 times
    assert any("410 Gone" in r.message for r in caplog.records)


def test_ossinsight_200_parses_and_filters_by_min_stars(monkeypatch):
    payload = {
        "data": {
            "rows": [
                {"repo_name": "acme/hot", "stars": "120", "description": "fast tool", "language": "Python"},
                {"repo_name": "acme/small", "stars": "5", "description": "tiny", "language": "Go"},
            ]
        }
    }
    monkeypatch.setattr(ossinsight, "http_get", lambda url, **kw: DummyResp(200, payload=payload))
    out = ossinsight.fetch({"period": "past_week", "languages": ["All"], "min_stars": 20}, SimpleNamespace())
    assert len(out) == 1
    assert out[0].url == "https://github.com/acme/hot"
    assert out[0].meta["stars_gained"] == 120


def test_reddit_honors_x_ratelimit_reset_when_retry_after_missing(monkeypatch):
    sleeps: list[float] = []
    responses = [
        DummyResp(429, headers={"x-ratelimit-reset": "12"}),
        DummyResp(200, content=_atom("Post", "https://www.reddit.com/r/ClaudeAI/1")),
    ]

    monkeypatch.setattr(reddit, "http_get", lambda url, **kw: responses.pop(0))
    monkeypatch.setattr(reddit.time, "sleep", lambda s: sleeps.append(s))

    out = reddit.fetch({"subreddits": ["ClaudeAI"], "limit": 5}, SimpleNamespace())
    assert len(out) == 1
    assert sleeps == [12]


def test_reddit_bails_early_on_consecutive_blocks(monkeypatch, caplog):
    hits: list[str] = []

    def fake_get(url, limit):
        hits.append(url)
        return DummyResp(404)

    monkeypatch.setattr(reddit, "_get", fake_get)
    monkeypatch.setattr(reddit.time, "sleep", lambda *_a, **_k: None)

    with caplog.at_level(logging.WARNING, logger=reddit.log.name):
        out = reddit.fetch(
            {"subreddits": ["Sub1", "Sub2", "Sub3", "Sub4", "Sub5"]},
            SimpleNamespace(),
        )

    assert out == []
    assert len(hits) == reddit.MAX_CONSECUTIVE_BLOCKS
    assert any("skipping remaining subreddits" in r.message for r in caplog.records)


def test_shipped_sources_config_reflects_twitter_cli_and_disabled_dead_feeds():
    cfg = yaml.safe_load(Path("config/sources.yaml").read_text(encoding="utf-8"))
    assert cfg["x"]["enabled"] is True
    assert cfg["x"]["feed_enabled"] is True
    assert cfg["x"]["max_requests"] <= 40
    assert cfg["x"]["request_delay_min_s"] >= 2.0
    assert cfg["ossinsight"]["enabled"] is False
    assert cfg["reddit"]["enabled"] is False
    assert cfg["reddit_users"]["enabled"] is False
    assert cfg["crackscan"]["use_vault_seed_lane"] is False
