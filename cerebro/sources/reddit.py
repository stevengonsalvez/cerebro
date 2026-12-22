from __future__ import annotations

import logging
import time

import feedparser

from ..models import Signal
from .base import http_get, now_iso

# Note: Reddit shut down public unauthenticated RSS feeds (returning HTTP 404 with
# x-ratelimit-remaining: 0.0 and HTTP 429 on subsequent hits) and returns HTTP 403
# on unauthenticated .json endpoints. If re-enabled (e.g. behind OAuth/proxy), this
# adapter honors Retry-After / x-ratelimit-reset once and bails early on hard blocks
# so it never wastes sleeps across every subreddit.

log = logging.getLogger(__name__)
MAX_CONSECUTIVE_BLOCKS = 2


def _retry_delay_s(headers) -> int:
    raw = headers.get("retry-after") or headers.get("x-ratelimit-reset") or "5"
    try:
        return max(1, min(int(float(raw)), 30))
    except (TypeError, ValueError):
        return 5


def _get(url, limit):
    r = http_get(url, params={"limit": limit})
    if r.status_code == 429:
        time.sleep(_retry_delay_s(r.headers))
        r = http_get(url, params={"limit": limit})
    return r


def fetch(cfg: dict, settings) -> list[Signal]:
    out: list[Signal] = []
    listing = cfg.get("listing", "new")
    limit = cfg.get("limit", 25)
    consecutive_blocks = 0
    for i, sub in enumerate(cfg.get("subreddits", [])):
        if i:
            time.sleep(2)
        r = _get(f"https://www.reddit.com/r/{sub}/{listing}/.rss", limit)
        if r.status_code != 200:
            if r.status_code in (403, 404, 410, 429):
                consecutive_blocks += 1
                if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
                    log.warning(
                        "reddit: public RSS blocked/unavailable (HTTP %s on r/%s); skipping remaining subreddits",
                        r.status_code,
                        sub,
                    )
                    break
            continue
        consecutive_blocks = 0
        for e in feedparser.parse(r.content).entries[:limit]:
            out.append(Signal(
                url=e.get("link", ""), title=e.get("title", ""), source="reddit",
                captured=now_iso(),
                meta={"sub": sub, "published": e.get("published", "")},
            ))
    return out
