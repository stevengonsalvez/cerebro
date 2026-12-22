from __future__ import annotations

import datetime
import email.utils
import glob
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import subprocess
import time
from typing import Any

from ..models import Signal
from .base import now_iso

# Free, headless X/Twitter reads via twitter-cli (v0.8.5+).
# Uses browser cookie auto-extraction (Chrome/Arc/Firefox/Edge/Brave via twitter-cli),
# with env-var fallback (TWITTER_AUTH_TOKEN + TWITTER_CT0, or legacy X_AUTH_TOKEN + X_CT0)
# and read-only Firefox cookies.sqlite fallback for headless launchd runs.
# Enforces randomized jitter, conservative per-run request/item ceilings, timeouts,
# and a circuit breaker on auth/rate-limit/lock errors. Skips gracefully if auth fails.

log = logging.getLogger(__name__)

DEFAULT_CLI_FALLBACK = os.path.expanduser("~/.local/bin/twitter")

DEFAULT_DELAY_MIN_S = 2.5
DEFAULT_DELAY_MAX_S = 5.5
DEFAULT_TIMEOUT_S = 45
HARD_MAX_TIMEOUT_S = 90
DEFAULT_MAX_RUN_S = 180
DEFAULT_MAX_REQUESTS = 25
HARD_MAX_REQUESTS = 40
DEFAULT_MAX_CONSECUTIVE_ERRORS = 3

DEFAULT_PER_QUERY = 12
HARD_MAX_PER_QUERY = 25
DEFAULT_FEED_MAX = 30
HARD_MAX_FEED = 60

HARD_MAX_BEAST_PER = 40
HARD_MAX_BEAST_FEED = 80
HARD_MAX_BEAST_THREADS = 10
HARD_MAX_BEAST_REPLIES = 15

_GH = re.compile(r"github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)")
_SKIP_DOMAINS = ("x.com", "twitter.com", "t.co", "pic.", "pbs.twimg.com", "video.twimg.com")

_FATAL_ERROR_CODES = frozenset({
    "auth_error",
    "authentication_error",
    "unauthorized",
    "forbidden",
    "rate_limit",
    "rate_limited",
    "account_locked",
})
_FATAL_ERROR_NEEDLES = (
    "401",
    "403",
    "429",
    "rate limit",
    "rate-limit",
    "locked",
    "suspended",
    "cookie expired",
    "not authenticated",
    "no twitter cookies",
)


def _find_cli(cfg: dict) -> str | None:
    """Locate the twitter-cli binary."""
    explicit = cfg.get("cli_bin") or os.environ.get("TWITTER_CLI_BIN")
    if explicit:
        expanded = os.path.expanduser(str(explicit))
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
        return None
    found = shutil.which("twitter")
    if found:
        return found
    if os.path.isfile(DEFAULT_CLI_FALLBACK) and os.access(DEFAULT_CLI_FALLBACK, os.X_OK):
        return DEFAULT_CLI_FALLBACK
    return None


def _env_cookies() -> dict[str, str]:
    """Read X/Twitter auth cookies from env (TWITTER_* preferred, legacy X_* fallback)."""
    at = os.environ.get("TWITTER_AUTH_TOKEN") or os.environ.get("X_AUTH_TOKEN")
    ct0 = os.environ.get("TWITTER_CT0") or os.environ.get("X_CT0")
    return {"auth_token": at, "ct0": ct0} if at and ct0 else {}


def _firefox_cookies() -> dict[str, str]:
    """Read-only Firefox cookies.sqlite fallback for headless environments."""
    patterns = (
        os.path.expanduser("~/Library/Application Support/Firefox/Profiles/*/cookies.sqlite"),
        os.path.expanduser("~/.mozilla/firefox/*/cookies.sqlite"),
    )
    for pat in patterns:
        for path in glob.glob(pat):
            try:
                con = sqlite3.connect(f"file:{path}?immutable=1", uri=True)
                rows = con.execute(
                    "SELECT name,value FROM moz_cookies WHERE host='x.com' OR host LIKE '%.x.com'"
                    " OR host='twitter.com' OR host LIKE '%.twitter.com'"
                ).fetchall()
                con.close()
            except sqlite3.Error:
                continue
            d = {n: v for n, v in rows}
            if d.get("auth_token") and d.get("ct0"):
                return {"auth_token": d["auth_token"], "ct0": d["ct0"]}
    return {}


def _build_env(cfg: dict, cookies: dict[str, str] | None = None) -> dict[str, str]:
    """Build subprocess environment with cookie and browser settings."""
    env = dict(os.environ)
    ck = cookies if cookies is not None else _env_cookies()
    if ck.get("auth_token") and ck.get("ct0"):
        env["TWITTER_AUTH_TOKEN"] = ck["auth_token"]
        env["TWITTER_CT0"] = ck["ct0"]
    browser = cfg.get("browser")
    if browser and not env.get("TWITTER_BROWSER"):
        env["TWITTER_BROWSER"] = str(browser)
    return env


def _is_fatal_error(err: dict[str, Any] | None) -> bool:
    """Return True when an error indicates auth failure, rate limit, or account lock."""
    if not err:
        return False
    code = str(err.get("code") or "").lower()
    if code in _FATAL_ERROR_CODES:
        return True
    msg = str(err.get("message") or "").lower()
    return any(needle in msg for needle in _FATAL_ERROR_NEEDLES)


def _run_cli(
    cli_bin: str,
    args: list[str],
    env: dict[str, str],
    timeout_s: int,
) -> tuple[bool, Any, dict[str, Any] | None]:
    """Invoke twitter-cli with --json and parse its structured envelope."""
    cmd = [cli_bin, *args, "--json"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, None, {"code": "timeout", "message": f"twitter-cli timed out after {timeout_s}s"}
    except OSError as exc:
        return False, None, {"code": "exec_error", "message": str(exc)}

    raw = (proc.stdout or "").strip()
    if not raw:
        err_text = (proc.stderr or "").strip()[:300]
        return False, None, {
            "code": "cli_error",
            "message": err_text or f"twitter-cli exited with code {proc.returncode}",
        }

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return False, None, {"code": "invalid_json", "message": f"invalid JSON from twitter-cli: {exc}"}

    if isinstance(payload, dict):
        if payload.get("ok") is True:
            return True, payload.get("data"), None
        if payload.get("ok") is False:
            err = payload.get("error")
            if isinstance(err, dict):
                return False, None, err
            return False, None, {"code": "api_error", "message": str(err or "unknown error")}
        return True, payload, None

    if isinstance(payload, list):
        return True, payload, None

    return False, None, {"code": "unexpected_payload", "message": f"unexpected JSON type: {type(payload).__name__}"}


def _preflight_auth(cli_bin: str, cfg: dict, timeout_s: int) -> dict[str, str] | None:
    """Verify twitter-cli authentication before issuing read requests.

    Tries env cookies (if set) or twitter-cli's native browser cookie extraction first.
    If that fails and no explicit env cookies were provided, falls back to reading
    Firefox cookies.sqlite directly (read-only) and retries status once.
    """
    env_ck = _env_cookies()
    env = _build_env(cfg, cookies=env_ck)
    ok, data, err = _run_cli(cli_bin, ["status"], env, timeout_s=min(timeout_s, 30))
    if ok and isinstance(data, dict) and data.get("authenticated"):
        return env

    if not env_ck:
        ff_ck = _firefox_cookies()
        if ff_ck:
            ff_env = _build_env(cfg, cookies=ff_ck)
            ok2, data2, err2 = _run_cli(cli_bin, ["status"], ff_env, timeout_s=min(timeout_s, 30))
            if ok2 and isinstance(data2, dict) and data2.get("authenticated"):
                log.info("x: authenticated via Firefox cookies.sqlite fallback")
                return ff_env
            err = err2 or err

    msg = (err or {}).get("message", "unauthenticated")
    log.warning("x: twitter-cli auth check failed (%s); skipping X cleanly", msg)
    return None


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


def _clamp_float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


class _Throttle:
    """Inter-request jitter, hard request/time ceilings, and error circuit breaker."""

    def __init__(
        self,
        *,
        delay_min_s: float,
        delay_max_s: float,
        max_requests: int,
        max_run_s: float,
        max_consecutive_errors: int,
    ) -> None:
        self.delay_min_s = delay_min_s
        self.delay_max_s = max(delay_min_s, delay_max_s)
        self.max_requests = max_requests
        self.max_run_s = max_run_s
        self.max_consecutive_errors = max_consecutive_errors
        self.calls = 0
        self.consecutive_errors = 0
        self.tripped = False
        self.trip_reason = ""
        self._started = time.monotonic()

    def remaining_s(self) -> float:
        return self.max_run_s - (time.monotonic() - self._started)

    def can_call(self) -> bool:
        if self.tripped:
            return False
        if self.calls >= self.max_requests:
            self._trip(f"reached conservative request ceiling ({self.max_requests})")
            return False
        if self.remaining_s() <= 0:
            self._trip(f"reached run time budget ({self.max_run_s:.0f}s)")
            return False
        if self.consecutive_errors >= self.max_consecutive_errors:
            self._trip(f"{self.consecutive_errors} consecutive CLI errors")
            return False
        return True

    def before_call(self) -> bool:
        """Apply randomized jitter sleep before a call; return False if halted."""
        if not self.can_call():
            return False
        if self.calls > 0 and self.delay_max_s > 0:
            nap = random.uniform(self.delay_min_s, self.delay_max_s)
            rem = self.remaining_s()
            if rem <= 0:
                self._trip(f"reached run time budget ({self.max_run_s:.0f}s)")
                return False
            time.sleep(min(nap, rem))
        self.calls += 1
        return True

    def record_ok(self) -> None:
        self.consecutive_errors = 0

    def record_error(self, err: dict[str, Any] | None, *, count_toward_streak: bool = True) -> None:
        if _is_fatal_error(err):
            msg = (err or {}).get("message", "rate limit or auth error")
            self._trip(f"fatal X error: {msg}")
            return
        if count_toward_streak:
            self.consecutive_errors += 1
            if self.consecutive_errors >= self.max_consecutive_errors:
                self._trip(f"{self.consecutive_errors} consecutive CLI errors")

    def _trip(self, reason: str) -> None:
        if not self.tripped:
            self.tripped = True
            self.trip_reason = reason
            log.warning("x: halting further X requests (%s)", reason)


def _links(tweet: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for u in tweet.get("urls") or []:
        if not isinstance(u, str) or not u:
            continue
        low = u.lower()
        if any(dom in low for dom in _SKIP_DOMAINS):
            continue
        out.append(u)
    return out


def _author_username(tweet: dict[str, Any]) -> str:
    author = tweet.get("author") or {}
    if isinstance(author, dict):
        return str(author.get("screenName") or author.get("username") or "").lstrip("@")
    return ""


def _metrics(tweet: dict[str, Any]) -> dict[str, Any]:
    m = tweet.get("metrics") or {}
    if not isinstance(m, dict):
        m = {}
    return {
        "author": _author_username(tweet),
        "likes": int(m.get("likes") or 0),
        "retweets": int(m.get("retweets") or 0),
        "replies": int(m.get("replies") or 0),
        "views": m.get("views"),
    }


def _tweet_text(tweet: dict[str, Any]) -> str:
    text = str(tweet.get("text") or "").strip()
    quoted = tweet.get("quotedTweet")
    if isinstance(quoted, dict) and quoted.get("text"):
        q_author = (quoted.get("author") or {}).get("screenName") or ""
        q_prefix = f"@{q_author}: " if q_author else ""
        q_body = str(quoted["text"]).strip()
        if q_body:
            text = f"{text}\n\n[quoted {q_prefix}{q_body}]" if text else f"[quoted {q_prefix}{q_body}]"
    return text


def _to_signals(tweet: dict[str, Any], query: str, explode_min: int) -> list[Signal]:
    tweet_id = str(tweet.get("id") or "").strip()
    username = _author_username(tweet)
    raw_text = str(tweet.get("text") or "").strip()
    full_text = _tweet_text(tweet)
    if not tweet_id or not username:
        return []

    eng = _metrics(tweet)
    links = _links(tweet)
    via = f"https://x.com/{username}/status/{tweet_id}"

    if len(links) >= explode_min:
        return [
            Signal(
                url=u,
                title=(_GH.search(u).group(1) if _GH.search(u) else u),
                source="x",
                clean_text=raw_text[:500],
                captured=now_iso(),
                meta={**eng, "query": query, "via_tweet": via, "exploded": True},
            )
            for u in links
        ]

    return [
        Signal(
            url=via,
            title=raw_text[:200] or via,
            source="x",
            clean_text=full_text,
            captured=now_iso(),
            meta={**eng, "query": query},
        )
    ]


def _parse_tweet_dt(tweet: dict[str, Any]) -> datetime.datetime | None:
    iso_val = tweet.get("createdAtISO")
    if isinstance(iso_val, str) and iso_val:
        try:
            dt = datetime.datetime.fromisoformat(iso_val.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            pass
    raw_val = tweet.get("createdAt")
    if isinstance(raw_val, str) and raw_val:
        try:
            dt = email.utils.parsedate_to_datetime(raw_val)
            return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
        except (TypeError, ValueError):
            pass
    return None


def _within(dt: datetime.datetime | None, cutoff: datetime.datetime) -> bool:
    """Keep tweets within the time window; None date is kept conservatively."""
    if dt is None:
        return True
    return dt >= cutoff


def _walk_thread(
    cli_bin: str,
    env: dict[str, str],
    root: dict[str, Any],
    *,
    max_replies: int,
    explode_min: int,
    timeout_s: int,
    throttle: _Throttle,
) -> tuple[list[Signal], str]:
    root_id = str(root.get("id") or "").strip()
    if not root_id or not throttle.before_call():
        return [], ""

    ok, data, err = _run_cli(
        cli_bin,
        ["tweet", root_id, "-n", str(max_replies)],
        env,
        timeout_s=timeout_s,
    )
    if not ok or not isinstance(data, list):
        throttle.record_error(err)
        return [], ""

    throttle.record_ok()
    extra_sigs: list[Signal] = []
    ctx: list[str] = []
    for item in data:
        if not isinstance(item, dict) or str(item.get("id") or "") == root_id:
            continue
        user = _author_username(item)
        body = str(item.get("text") or "").strip()
        if user and body:
            ctx.append(f"@{user}: {body}")
        if _links(item):
            extra_sigs.extend(_to_signals(item, f"thread:{root_id}", explode_min))

    thread_text = ("\n\n-- thread --\n" + "\n".join(ctx)) if ctx else ""
    return extra_sigs, thread_text


def _clean_handle(handle: Any) -> str:
    return str(handle or "").strip().lstrip("@")


def _collect(cfg: dict) -> list[Signal]:
    cli_bin = _find_cli(cfg)
    if not cli_bin:
        log.warning("x: twitter-cli binary not found; skipping X cleanly")
        return []

    timeout_s = _clamp_int(cfg.get("timeout_s"), DEFAULT_TIMEOUT_S, 5, HARD_MAX_TIMEOUT_S)
    env = _preflight_auth(cli_bin, cfg, timeout_s=timeout_s)
    if env is None:
        return []

    delay_min_s = _clamp_float(cfg.get("request_delay_min_s"), DEFAULT_DELAY_MIN_S, 0.0, 30.0)
    delay_max_s = _clamp_float(cfg.get("request_delay_max_s"), DEFAULT_DELAY_MAX_S, delay_min_s, 60.0)
    max_requests = _clamp_int(cfg.get("max_requests"), DEFAULT_MAX_REQUESTS, 1, HARD_MAX_REQUESTS)
    max_run_s = _clamp_float(cfg.get("max_run_seconds"), DEFAULT_MAX_RUN_S, 10.0, 600.0)
    max_consec = _clamp_int(cfg.get("max_consecutive_errors"), DEFAULT_MAX_CONSECUTIVE_ERRORS, 1, 10)

    throttle = _Throttle(
        delay_min_s=delay_min_s,
        delay_max_s=delay_max_s,
        max_requests=max_requests,
        max_run_s=max_run_s,
        max_consecutive_errors=max_consec,
    )

    explode_min = _clamp_int(cfg.get("explode_min_links"), 3, 1, 20)
    min_likes = _clamp_int(cfg.get("min_likes"), 0, 0, 1_000_000)
    beast = bool(cfg.get("beast", False))
    search_type = str(cfg.get("search_type", "latest")).lower()
    if search_type not in {"top", "latest", "photos", "videos"}:
        search_type = "latest"

    out: list[Signal] = []
    seen: set[str] = set()

    def push(sigs: list[Signal]) -> None:
        for s in sigs:
            if s.url and s.url not in seen:
                seen.add(s.url)
                out.append(s)

    def fetch_tweets(args: list[str], *, is_search: bool = False) -> tuple[list[dict[str, Any]], bool]:
        """Run one read command under throttle. Returns (tweets, search_endpoint_gone)."""
        if not throttle.before_call():
            return [], False
        ok, data, err = _run_cli(cli_bin, args, env, timeout_s=timeout_s)
        if not ok:
            code = str((err or {}).get("code") or "").lower()
            if is_search and code == "not_found":
                log.warning(
                    "x: twitter-cli search returned 404 (%s); skipping remaining search_terms this run",
                    (err or {}).get("message", "not_found"),
                )
                throttle.record_error(err, count_toward_streak=False)
                return [], True
            log.warning("x: command %s failed: %s", args[:2], (err or {}).get("message", "unknown error"))
            throttle.record_error(err)
            return [], False
        throttle.record_ok()
        if not isinstance(data, list):
            return [], False
        return [t for t in data if isinstance(t, dict)], False

    if beast:
        window_h = _clamp_int(cfg.get("beast_window_hours"), 24, 1, 168)
        beast_max_per = _clamp_int(cfg.get("beast_max_per"), 30, 1, HARD_MAX_BEAST_PER)
        beast_feed_max = _clamp_int(cfg.get("beast_feed_max"), 50, 1, HARD_MAX_BEAST_FEED)
        max_threads = _clamp_int(cfg.get("beast_max_threads"), 10, 0, HARD_MAX_BEAST_THREADS)
        thread_replies = _clamp_int(cfg.get("beast_thread_replies"), 15, 1, HARD_MAX_BEAST_REPLIES)
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=window_h)
        walks = 0

        def ingest_beast(tweet: dict[str, Any], query: str) -> None:
            nonlocal walks
            sigs = _to_signals(tweet, query, explode_min)
            replies = int((tweet.get("metrics") or {}).get("replies") or 0)
            if replies > 0 and walks < max_threads and throttle.can_call():
                walks += 1
                extra, thread_text = _walk_thread(
                    cli_bin,
                    env,
                    tweet,
                    max_replies=thread_replies,
                    explode_min=explode_min,
                    timeout_s=timeout_s,
                    throttle=throttle,
                )
                if thread_text and sigs and not sigs[0].meta.get("exploded"):
                    sigs[0].clean_text += thread_text
                sigs += extra
            push(sigs)

        if cfg.get("beast_feed", True):
            tweets, _ = fetch_tweets(["feed", "-t", "following", "-n", str(beast_feed_max)])
            for t in tweets:
                if not _within(_parse_tweet_dt(t), cutoff):
                    continue
                ingest_beast(t, "feed:following")

        for raw_handle in cfg.get("accounts", []):
            if not throttle.can_call():
                break
            handle = _clean_handle(raw_handle)
            if not handle:
                continue
            tweets, _ = fetch_tweets(["user-posts", handle, "-n", str(beast_max_per)])
            for t in tweets:
                if not _within(_parse_tweet_dt(t), cutoff):
                    continue
                ingest_beast(t, f"@{handle}")

        for term in cfg.get("search_terms", []):
            if not throttle.can_call():
                break
            term_s = str(term).strip()
            if not term_s:
                continue
            tweets, search_gone = fetch_tweets(
                ["search", term_s, "-t", "latest", "-n", str(beast_max_per)],
                is_search=True,
            )
            if search_gone:
                break
            for t in tweets:
                if not _within(_parse_tweet_dt(t), cutoff):
                    break
                ingest_beast(t, term_s)

        return out

    # Normal mode: conservative, account-safe reads.
    # Order: following feed -> curated roster accounts -> search terms (so a SearchTimeline
    # outage never starves the curated lanes).
    per = _clamp_int(cfg.get("per_query"), DEFAULT_PER_QUERY, 1, HARD_MAX_PER_QUERY)

    if cfg.get("feed_enabled", True):
        feed_type = str(cfg.get("feed_type", "following")).lower()
        if feed_type not in {"following", "for-you"}:
            feed_type = "following"
        feed_max = _clamp_int(cfg.get("feed_max"), DEFAULT_FEED_MAX, 1, HARD_MAX_FEED)
        tweets, _ = fetch_tweets(["feed", "-t", feed_type, "-n", str(feed_max)])
        for t in tweets:
            push(_to_signals(t, f"feed:{feed_type}", explode_min))

    for raw_handle in cfg.get("accounts", []):
        if not throttle.can_call():
            break
        handle = _clean_handle(raw_handle)
        if not handle:
            continue
        tweets, _ = fetch_tweets(["user-posts", handle, "-n", str(per)])
        for t in tweets:
            push(_to_signals(t, f"@{handle}", explode_min))

    for term in cfg.get("search_terms", []):
        if not throttle.can_call():
            break
        term_s = str(term).strip()
        if not term_s:
            continue
        tweets, search_gone = fetch_tweets(
            ["search", term_s, "-t", search_type, "-n", str(per)],
            is_search=True,
        )
        if search_gone:
            break
        for t in tweets:
            likes = int((t.get("metrics") or {}).get("likes") or 0)
            if likes < min_likes:
                continue
            push(_to_signals(t, term_s, explode_min))

    return out


def fetch(cfg: dict, settings) -> list[Signal]:
    try:
        return _collect(cfg)
    except Exception as exc:  # noqa: BLE001 - stale cookies / X outage must skip gracefully
        log.warning("x: unexpected error (%s); skipping X cleanly", exc)
        return []
