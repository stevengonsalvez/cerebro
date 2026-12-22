from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from cerebro.models import Signal
from cerebro.process import extract
from cerebro.sources import SOURCES, security_feeds


class DummyResp:
    def __init__(self, status_code=200, *, content=b"", payload=None, json_error=False):
        self.status_code = status_code
        self.content = content
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("bad json")
        return self._payload


RSS_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Test Sec Feed</title>
<item><title>CVE-2026-0001 advisory&#x3f;</title><link>https://sec.example/1</link>
<description>Critical advisory summary.</description><pubDate>Tue, 22 Dec 2026 08:00:00 GMT</pubDate></item>
<item><title>CVE-2026-0002 advisory</title><link>https://sec.example/2</link>
<description>Second advisory.</description><pubDate>Tue, 22 Dec 2026 07:00:00 GMT</pubDate></item>
</channel></rss>
"""


def test_security_feeds_source_is_registered() -> None:
    assert SOURCES["security_feeds"] is security_feeds.fetch


def test_json_feed_parses_items_tags_and_caveat(monkeypatch) -> None:
    payload = {
        "version": "https://jsonfeed.org/version/1.1",
        "items": [
            {
                "id": "https://pwn.watch/i/example-1",
                "url": "https://pwn.watch/i/example-1",
                "title": "[critical] Example flaw (CVE-2026-9999)",
                "summary": "Unpatched vulnerability reported.",
                "date_modified": "2026-12-20T08:01:00.000Z",
                "tags": ["patch", "critical"],
            },
            {
                "url": "https://pwn.watch/i/example-2",
                "title": "[high] Second flaw",
                "summary": "Should be capped by limit=1.",
            },
        ],
    }
    monkeypatch.setattr(security_feeds, "http_get", lambda url, **kw: DummyResp(200, payload=payload))
    monkeypatch.setattr(security_feeds.time, "sleep", lambda *_a, **_k: None)

    got = security_feeds.fetch(
        {
            "request_delay_s": 0,
            "feeds": [
                {
                    "name": "pwn_watch_patch",
                    "kind": "json_feed",
                    "url": "https://pwn.watch/feed.json",
                    "limit": 1,
                    "tags": ["threat-intel"],
                    "caveat": "Not a complete live view.",
                }
            ],
        },
        SimpleNamespace(),
    )

    assert len(got) == 1
    sig = got[0]
    assert sig.source == "security"
    assert sig.url == "https://pwn.watch/i/example-1"
    assert sig.meta["feed_name"] == "pwn_watch_patch"
    assert sig.meta["published"] == "2026-12-20T08:01:00.000Z"
    assert sig.meta["skip_extract"] is True
    assert "Not a complete live view." in sig.clean_text
    assert {"security", "cyber", "threat-intel", "patch", "critical"} <= set(sig.topic_tags)
    assert sig.source_tags == ["security-feeds", "security/pwn_watch_patch"]


def test_rss_feed_parses_and_respects_delay_and_limit(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(security_feeds, "http_get", lambda url, **kw: DummyResp(200, content=RSS_SAMPLE))
    monkeypatch.setattr(security_feeds.time, "sleep", lambda s: sleeps.append(s))

    got = security_feeds.fetch(
        {
            "request_delay_s": 1.5,
            "feeds": [
                {"name": "sans_isc_rss", "kind": "rss", "url": "https://isc.sans.edu/rssfeed.xml", "limit": 1},
                {"name": "bleeping_rss", "kind": "rss", "url": "https://www.bleepingcomputer.com/feed/", "limit": 2},
                {"name": "disabled_feed", "kind": "rss", "enabled": False, "url": "https://skip.example/feed"},
            ],
        },
        SimpleNamespace(),
    )

    assert len(got) == 3
    assert got[0].title == "CVE-2026-0001 advisory?"
    assert [s.meta["feed_name"] for s in got] == ["sans_isc_rss", "bleeping_rss", "bleeping_rss"]
    assert sleeps == [1.5]


@pytest.mark.parametrize("status", [401, 403, 404, 410, 429, 500])
def test_http_errors_skip_feed_gracefully(monkeypatch, caplog, status: int) -> None:
    monkeypatch.setattr(security_feeds, "http_get", lambda url, **kw: DummyResp(status))
    with caplog.at_level(logging.WARNING, logger=security_feeds.log.name):
        got = security_feeds.fetch(
            {
                "request_delay_s": 0,
                "feeds": [
                    {"name": "blocked_rss", "kind": "rss", "url": "https://blocked.example/feed"},
                    {"name": "blocked_json", "kind": "json_feed", "url": "https://blocked.example/feed.json"},
                ],
            },
            SimpleNamespace(),
        )
    assert got == []
    assert sum("skipping" in r.message for r in caplog.records) == 2


def test_invalid_json_and_network_exception_skip_gracefully(monkeypatch) -> None:
    def fake_get(url, **kw):
        if "boom" in url:
            raise TimeoutError("timed out")
        return DummyResp(200, json_error=True)

    monkeypatch.setattr(security_feeds, "http_get", fake_get)
    got = security_feeds.fetch(
        {
            "request_delay_s": 0,
            "feeds": [
                {"name": "bad_json", "kind": "json_feed", "url": "https://bad.example/feed.json"},
                {"name": "boom_rss", "kind": "rss", "url": "https://boom.example/feed.xml"},
                {"name": "bad_kind", "kind": "scrape_html", "url": "https://nope.example/"},
            ],
        },
        SimpleNamespace(),
    )
    assert got == []


def test_threatfox_skips_when_auth_key_unset(monkeypatch, caplog) -> None:
    import requests

    monkeypatch.delenv("THREATFOX_AUTH_KEY", raising=False)

    def fail_post(*a, **k):
        raise AssertionError("ThreatFox must not hit the wire without Auth-Key")

    monkeypatch.setattr(requests, "post", fail_post)
    with caplog.at_level(logging.WARNING, logger=security_feeds.log.name):
        got = security_feeds.fetch(
            {
                "request_delay_s": 0,
                "feeds": [
                    {"name": "threatfox_api", "kind": "threatfox_api", "auth_key_env": "THREATFOX_AUTH_KEY"}
                ],
            },
            SimpleNamespace(),
        )
    assert got == []
    assert any("THREATFOX_AUTH_KEY is not set" in r.message for r in caplog.records)


def test_threatfox_fetches_with_auth_key(monkeypatch) -> None:
    import requests

    monkeypatch.setenv("THREATFOX_AUTH_KEY", "test-placeholder")
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["auth_header_present"] = bool((headers or {}).get("Auth-Key"))
        return DummyResp(
            200,
            payload={
                "query_status": "ok",
                "data": [
                    {
                        "id": "12345",
                        "ioc": "bad.example:443",
                        "ioc_type": "domain",
                        "malware_printable": "ExampleStealer",
                        "threat_type_desc": "botnet_cc",
                        "confidence_level": 90,
                        "first_seen": "2026-12-22 06:00:00 UTC",
                        "tags": ["stealer"],
                    }
                ],
            },
        )

    monkeypatch.setattr(requests, "post", fake_post)
    got = security_feeds.fetch(
        {
            "request_delay_s": 0,
            "feeds": [
                {
                    "name": "threatfox_api",
                    "kind": "threatfox_api",
                    "auth_key_env": "THREATFOX_AUTH_KEY",
                    "tags": ["threat-intel", "ioc"],
                    "days": 2,
                    "limit": 5,
                }
            ],
        },
        SimpleNamespace(),
    )
    assert captured["auth_header_present"] is True
    assert captured["json"] == {"query": "get_iocs", "days": 2}
    assert len(got) == 1
    assert got[0].url == "https://threatfox.abuse.ch/ioc/12345/"
    assert got[0].meta["ioc_type"] == "domain"
    assert {"security", "threat-intel", "ioc", "stealer"} <= set(got[0].topic_tags)


def test_extract_honours_skip_extract_meta(monkeypatch) -> None:
    def fail_get(*a, **k):
        raise AssertionError("extract must skip URLs with skip_extract=True")

    monkeypatch.setattr(extract, "http_get", fail_get)
    sig = Signal(
        url="https://www.bleepingcomputer.com/news/security/example/",
        title="Short RSS title",
        source="security",
        clean_text="Short summary.",
        meta={"skip_extract": True},
    )
    extract.enrich([sig])
    assert sig.clean_text == "Short summary."


def test_shipped_security_sources_config_is_conservative_and_honest() -> None:
    cfg = yaml.safe_load(Path("config/sources.yaml").read_text(encoding="utf-8"))
    sec = cfg["security_feeds"]
    assert sec["enabled"] is True
    assert sec["request_delay_s"] >= 1.0
    assert sec["per_feed_limit"] <= 15

    by_name = {f["name"]: f for f in sec["feeds"]}
    for live in (
        "pwn_watch_patch",
        "pwn_watch_breach",
        "pwn_watch_supply_chain",
        "ransomware_live_rss",
        "sans_isc_rss",
        "bleepingcomputer_rss",
    ):
        assert by_name[live]["enabled"] is True
        assert by_name[live]["skip_extract"] is True
        assert by_name[live]["limit"] <= 15

    assert by_name["threatfox_api"]["enabled"] is False
    assert by_name["threatfox_api"]["auth_key_env"] == "THREATFOX_AUTH_KEY"

    seed_urls = {it["url"] for it in cfg["seed_urls"]["items"]}
    assert "https://www.huntress.com/blog/2026-rapid-response-rewind" in seed_urls
