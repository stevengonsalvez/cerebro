from __future__ import annotations

import datetime
import json
import logging
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from cerebro.sources import SOURCES, x_twitter_cli


def _tweet(
    tid: str,
    text: str = "hello world",
    screen_name: str = "simonw",
    *,
    likes: int = 25,
    retweets: int = 3,
    replies: int = 0,
    views: int = 500,
    urls: list[str] | None = None,
    created_iso: str | None = None,
    quoted: dict | None = None,
) -> dict:
    d = {
        "id": tid,
        "text": text,
        "author": {"id": "1", "name": screen_name, "screenName": screen_name},
        "metrics": {
            "likes": likes,
            "retweets": retweets,
            "replies": replies,
            "views": views,
        },
        "urls": urls or [],
    }
    if created_iso is not None:
        d["createdAtISO"] = created_iso
    if quoted is not None:
        d["quotedTweet"] = quoted
    return d


def _ok_proc(data) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["twitter"],
        returncode=0,
        stdout=json.dumps({"ok": True, "schema_version": "1", "data": data}),
        stderr="",
    )


def _err_proc(code: str, message: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["twitter"],
        returncode=1,
        stdout=json.dumps({"ok": False, "schema_version": "1", "error": {"code": code, "message": message}}),
        stderr="",
    )


def _authed_status():
    return _ok_proc({"authenticated": True, "user": {"username": "stevengonsalvez"}})


@pytest.fixture
def no_sleep(monkeypatch):
    naps: list[float] = []
    monkeypatch.setattr(x_twitter_cli.time, "sleep", lambda s: naps.append(s))
    return naps


def test_sources_registry_wires_x_to_twitter_cli():
    assert SOURCES["x"] is x_twitter_cli.fetch


def test_missing_binary_skips_gracefully(monkeypatch, caplog):
    monkeypatch.setattr(x_twitter_cli, "_find_cli", lambda cfg: None)
    with caplog.at_level(logging.WARNING, logger=x_twitter_cli.log.name):
        out = x_twitter_cli.fetch({"accounts": ["simonw"]}, SimpleNamespace())
    assert out == []
    assert any("not found" in r.message for r in caplog.records)


def test_graceful_skip_when_cookies_and_firefox_fallback_fail(monkeypatch, caplog):
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _err_proc("auth_error", "No Twitter cookies found.")

    monkeypatch.delenv("TWITTER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWITTER_CT0", raising=False)
    monkeypatch.delenv("X_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("X_CT0", raising=False)
    monkeypatch.setattr(x_twitter_cli, "_find_cli", lambda cfg: "/usr/local/bin/twitter")
    monkeypatch.setattr(x_twitter_cli, "_firefox_cookies", lambda: {})
    monkeypatch.setattr(x_twitter_cli.subprocess, "run", fake_run)

    with caplog.at_level(logging.WARNING, logger=x_twitter_cli.log.name):
        out = x_twitter_cli.fetch({"accounts": ["simonw"], "search_terms": ["ai"]}, SimpleNamespace())

    assert out == []
    assert len(calls) == 1
    assert calls[0][1] == "status"
    assert any("skipping X cleanly" in r.message for r in caplog.records)


def test_env_fallback_maps_legacy_x_vars_to_twitter_env(monkeypatch, no_sleep):
    seen_envs: list[dict[str, str]] = []

    def fake_run(cmd, **kw):
        seen_envs.append(kw["env"])
        if cmd[1] == "status":
            return _authed_status()
        return _ok_proc([_tweet("100", "env worked", "simonw")])

    monkeypatch.delenv("TWITTER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWITTER_CT0", raising=False)
    monkeypatch.setenv("X_AUTH_TOKEN", "legacy_at")
    monkeypatch.setenv("X_CT0", "legacy_ct0")
    monkeypatch.setattr(x_twitter_cli, "_find_cli", lambda cfg: "/bin/twitter")
    monkeypatch.setattr(x_twitter_cli.subprocess, "run", fake_run)

    sigs = x_twitter_cli.fetch({"feed_enabled": False, "accounts": ["simonw"]}, SimpleNamespace())
    assert len(sigs) == 1
    assert seen_envs[0]["TWITTER_AUTH_TOKEN"] == "legacy_at"
    assert seen_envs[0]["TWITTER_CT0"] == "legacy_ct0"


def test_firefox_sqlite_fallback_recovers_when_default_browser_auth_fails(monkeypatch, tmp_path, no_sleep):
    db = tmp_path / "cookies.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE moz_cookies (host TEXT, name TEXT, value TEXT)")
    con.execute("INSERT INTO moz_cookies VALUES ('.x.com', 'auth_token', 'ff_at')")
    con.execute("INSERT INTO moz_cookies VALUES ('.x.com', 'ct0', 'ff_ct0')")
    con.commit()
    con.close()

    monkeypatch.delenv("TWITTER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWITTER_CT0", raising=False)
    monkeypatch.delenv("X_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("X_CT0", raising=False)
    monkeypatch.setattr(x_twitter_cli.glob, "glob", lambda pat: [str(db)] if "Firefox" in pat else [])
    monkeypatch.setattr(x_twitter_cli, "_find_cli", lambda cfg: "/bin/twitter")

    status_attempts = 0

    def fake_run(cmd, **kw):
        nonlocal status_attempts
        if cmd[1] == "status":
            status_attempts += 1
            if kw["env"].get("TWITTER_AUTH_TOKEN") == "ff_at":
                return _authed_status()
            return _err_proc("auth_error", "Keychain denied")
        return _ok_proc([_tweet("200", "recovered via firefox", "bcherny")])

    monkeypatch.setattr(x_twitter_cli.subprocess, "run", fake_run)
    sigs = x_twitter_cli.fetch({"feed_enabled": False, "accounts": ["bcherny"]}, SimpleNamespace())

    assert status_attempts == 2
    assert len(sigs) == 1
    assert sigs[0].meta["author"] == "bcherny"


def test_normal_mode_feed_accounts_search_dedup_min_likes_and_jitter(monkeypatch, no_sleep):
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        sub = cmd[1]
        if sub == "status":
            return _authed_status()
        if sub == "feed":
            return _ok_proc([
                _tweet("1", "feed post", "alice", likes=2),
                _tweet(
                    "2",
                    "check this",
                    "bob",
                    quoted={"id": "99", "text": "quoted insight", "author": {"screenName": "carol"}},
                ),
            ])
        if sub == "user-posts":
            return _ok_proc([
                _tweet("1", "feed post", "alice", likes=2),  # duplicate of feed item
                _tweet("3", "curator post", "simonw", likes=1),
            ])
        if sub == "search":
            return _ok_proc([
                _tweet("4", "low engagement noise", "noisy", likes=3),
                _tweet("5", "high signal post", "dev", likes=50),
            ])
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(x_twitter_cli, "_find_cli", lambda cfg: "/bin/twitter")
    monkeypatch.setattr(x_twitter_cli.subprocess, "run", fake_run)
    monkeypatch.setattr(x_twitter_cli.random, "uniform", lambda a, b: (a + b) / 2.0)

    sigs = x_twitter_cli.fetch(
        {
            "feed_enabled": True,
            "feed_max": 20,
            "accounts": ["@simonw"],
            "search_terms": ["claude code"],
            "min_likes": 10,
            "per_query": 10,
            "request_delay_min_s": 2.0,
            "request_delay_max_s": 4.0,
        },
        SimpleNamespace(),
    )

    # 4 unique signals: feed(1, 2) + user-posts(3; 1 deduped) + search(5; 4 filtered by min_likes)
    assert [s.url for s in sigs] == [
        "https://x.com/alice/status/1",
        "https://x.com/bob/status/2",
        "https://x.com/simonw/status/3",
        "https://x.com/dev/status/5",
    ]
    assert "[quoted @carol: quoted insight]" in sigs[1].clean_text
    # 3 read commands (feed, user-posts, search) -> 2 jitter sleeps between them
    assert no_sleep == [3.0, 3.0]
    # Handle stripped of leading @
    user_cmd = [c for c in calls if c[1] == "user-posts"][0]
    assert user_cmd[2] == "simonw"


def test_listicle_explosion_turns_external_links_into_separate_signals():
    t = _tweet(
        "42",
        "Three great repos to watch",
        "sentient_agency",
        likes=100,
        urls=[
            "https://github.com/org/repo-one",
            "https://github.com/org/repo-two",
            "https://example.com/tool",
            "https://x.com/ignored/status/9",
            "https://t.co/ignored",
        ],
    )
    sigs = x_twitter_cli._to_signals(t, "@sentient_agency", explode_min=3)
    assert len(sigs) == 3
    assert [s.title for s in sigs] == ["org/repo-one", "org/repo-two", "https://example.com/tool"]
    assert all(s.source == "x" and s.meta["exploded"] is True for s in sigs)
    assert all(s.meta["via_tweet"] == "https://x.com/sentient_agency/status/42" for s in sigs)


def test_search_404_skips_remaining_search_terms_but_keeps_curated_signals(monkeypatch, no_sleep, caplog):
    search_calls = 0

    def fake_run(cmd, **kw):
        nonlocal search_calls
        sub = cmd[1]
        if sub == "status":
            return _authed_status()
        if sub == "feed":
            return _ok_proc([_tweet("10", "from feed", "alice")])
        if sub == "user-posts":
            return _ok_proc([_tweet("11", "from roster", "simonw")])
        if sub == "search":
            search_calls += 1
            return _err_proc("not_found", "Twitter API error (HTTP 404)")
        raise AssertionError(cmd)

    monkeypatch.setattr(x_twitter_cli, "_find_cli", lambda cfg: "/bin/twitter")
    monkeypatch.setattr(x_twitter_cli.subprocess, "run", fake_run)

    with caplog.at_level(logging.WARNING, logger=x_twitter_cli.log.name):
        sigs = x_twitter_cli.fetch(
            {
                "feed_enabled": True,
                "accounts": ["simonw"],
                "search_terms": ["term1", "term2", "term3", "term4"],
            },
            SimpleNamespace(),
        )

    assert search_calls == 1  # stopped after first 404, did not hammer remaining 3 terms
    assert len(sigs) == 2
    assert any("skipping remaining search_terms" in r.message for r in caplog.records)


def test_rate_limit_trips_circuit_breaker_and_returns_partial_results(monkeypatch, no_sleep, caplog):
    account_calls: list[str] = []

    def fake_run(cmd, **kw):
        sub = cmd[1]
        if sub == "status":
            return _authed_status()
        if sub == "user-posts":
            handle = cmd[2]
            account_calls.append(handle)
            if handle == "first":
                return _ok_proc([_tweet("1", "ok tweet", "first")])
            return _err_proc("rate_limit", "Twitter API error (HTTP 429): rate limited")
        raise AssertionError(f"should have halted before {cmd}")

    monkeypatch.setattr(x_twitter_cli, "_find_cli", lambda cfg: "/bin/twitter")
    monkeypatch.setattr(x_twitter_cli.subprocess, "run", fake_run)

    with caplog.at_level(logging.WARNING, logger=x_twitter_cli.log.name):
        sigs = x_twitter_cli.fetch(
            {
                "feed_enabled": False,
                "accounts": ["first", "second", "third", "fourth"],
                "search_terms": ["never-reached"],
            },
            SimpleNamespace(),
        )

    assert account_calls == ["first", "second"]
    assert [s.url for s in sigs] == ["https://x.com/first/status/1"]
    assert any("halting further X requests" in r.message for r in caplog.records)


def test_conservative_hard_caps_clamp_excessive_config(monkeypatch, no_sleep):
    seen_limits: dict[str, int] = {}
    read_calls = 0

    def fake_run(cmd, **kw):
        nonlocal read_calls
        sub = cmd[1]
        if sub == "status":
            return _authed_status()
        read_calls += 1
        n_idx = cmd.index("-n") + 1
        seen_limits[sub] = int(cmd[n_idx])
        return _ok_proc([])

    monkeypatch.setattr(x_twitter_cli, "_find_cli", lambda cfg: "/bin/twitter")
    monkeypatch.setattr(x_twitter_cli.subprocess, "run", fake_run)

    x_twitter_cli.fetch(
        {
            "feed_enabled": True,
            "feed_max": 9999,
            "per_query": 5000,
            "max_requests": 999,
            "accounts": [f"dev{i}" for i in range(60)],
        },
        SimpleNamespace(),
    )

    assert seen_limits["feed"] == x_twitter_cli.HARD_MAX_FEED
    assert seen_limits["user-posts"] == x_twitter_cli.HARD_MAX_PER_QUERY
    assert read_calls == x_twitter_cli.HARD_MAX_REQUESTS


def test_beast_mode_filters_window_and_walks_bounded_threads(monkeypatch, no_sleep):
    now = datetime.datetime.now(datetime.timezone.utc)
    recent_iso = (now - datetime.timedelta(hours=2)).isoformat()
    old_iso = (now - datetime.timedelta(hours=72)).isoformat()

    def fake_run(cmd, **kw):
        sub = cmd[1]
        if sub == "status":
            return _authed_status()
        if sub == "user-posts":
            return _ok_proc([
                _tweet("old-pin", "pinned old tweet", "simonw", created_iso=old_iso),
                _tweet("fresh-root", "fresh tweet", "simonw", replies=2, created_iso=recent_iso),
            ])
        if sub == "tweet":
            return _ok_proc([
                _tweet("fresh-root", "fresh tweet", "simonw", replies=2, created_iso=recent_iso),
                _tweet("reply-1", "great follow up", "bob", urls=["https://github.com/a/b"]),
            ])
        raise AssertionError(cmd)

    monkeypatch.setattr(x_twitter_cli, "_find_cli", lambda cfg: "/bin/twitter")
    monkeypatch.setattr(x_twitter_cli.subprocess, "run", fake_run)

    sigs = x_twitter_cli.fetch(
        {
            "beast": True,
            "beast_feed": False,
            "beast_window_hours": 24,
            "beast_max_threads": 5,
            "accounts": ["simonw"],
            "search_terms": [],
        },
        SimpleNamespace(),
    )

    urls = [s.url for s in sigs]
    assert "https://x.com/simonw/status/old-pin" not in urls
    assert "https://x.com/simonw/status/fresh-root" in urls
    assert "https://x.com/bob/status/reply-1" in urls
    root = [s for s in sigs if s.url.endswith("/fresh-root")][0]
    assert "@bob: great follow up" in root.clean_text


def test_timeout_is_handled_gracefully(monkeypatch, no_sleep):
    def fake_run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

    monkeypatch.setattr(x_twitter_cli, "_find_cli", lambda cfg: "/bin/twitter")
    monkeypatch.setattr(x_twitter_cli, "_firefox_cookies", lambda: {})
    monkeypatch.setattr(x_twitter_cli.subprocess, "run", fake_run)

    assert x_twitter_cli.fetch({"accounts": ["simonw"]}, SimpleNamespace()) == []
