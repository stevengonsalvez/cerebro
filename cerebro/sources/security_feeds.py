from __future__ import annotations

import html
import json
import logging
import os
import time
from typing import Any

import feedparser

from ..models import Signal
from .base import http_get, now_iso

log = logging.getLogger(__name__)

# Status codes that represent an expected block, auth gate, deprecation, or rate
# limit. Skip the individual feed loudly and move on so one restricted source never
# sinks the rest of the security lane or the daily run.
SKIP_STATUS_CODES = frozenset({401, 403, 404, 410, 429})

DEFAULT_LIMIT = 10
MAX_FEED_LIMIT = 30
DEFAULT_DELAY_S = 1.5
THREATFOX_API_URL = "https://threatfox-api.abuse.ch/api/v1/"


def _bounded_limit(value: Any, fallback: int = DEFAULT_LIMIT) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(1, min(n, MAX_FEED_LIMIT))


def _feed_tags(feed_cfg: dict) -> tuple[list[str], list[str]]:
    name = str(feed_cfg.get("name", "feed")).strip() or "feed"
    extra_topics = [str(t).strip() for t in feed_cfg.get("tags", []) if str(t).strip()]
    topic_tags = sorted(set(["security", "cyber", *extra_topics]))
    source_tags = ["security-feeds", f"security/{name}"]
    return topic_tags, source_tags


def _make_signal(
    *,
    url: str,
    title: str,
    summary: str,
    feed_cfg: dict,
    published: str = "",
    extra_tags: list[str] | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> Signal:
    topic_tags, source_tags = _feed_tags(feed_cfg)
    if extra_tags:
        topic_tags = sorted(set([*topic_tags, *(str(t).strip() for t in extra_tags if str(t).strip())]))
    name = str(feed_cfg.get("name", "feed")).strip() or "feed"
    caveat = str(feed_cfg.get("caveat", "")).strip()
    clean_text = " ".join((summary or "").split())[:2000]
    if caveat and caveat not in clean_text:
        clean_text = f"{clean_text} [Caveat: {caveat}]".strip()[:2000]
    meta: dict[str, Any] = {
        "feed": str(feed_cfg.get("url", "")),
        "feed_name": name,
        "published": published,
        "skip_extract": bool(feed_cfg.get("skip_extract", True)),
    }
    if caveat:
        meta["caveat"] = caveat
    if extra_meta:
        meta.update(extra_meta)
    return Signal(
        url=url.strip(),
        title=" ".join(html.unescape(title).split())[:300],
        source="security",
        captured=now_iso(),
        clean_text=clean_text,
        topic_tags=topic_tags,
        source_tags=source_tags,
        meta=meta,
    )


def _fetch_json_feed(feed_cfg: dict, limit: int) -> list[Signal]:
    url = str(feed_cfg.get("url", "")).strip()
    name = str(feed_cfg.get("name", url))
    if not url:
        return []
    resp = http_get(url)
    if resp.status_code in SKIP_STATUS_CODES:
        log.warning("security_feeds: %s returned HTTP %s; skipping", name, resp.status_code)
        return []
    if resp.status_code != 200:
        log.warning("security_feeds: %s returned unexpected HTTP %s; skipping", name, resp.status_code)
        return []
    try:
        payload = resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        log.warning("security_feeds: %s returned invalid JSON (%s); skipping", name, exc)
        return []
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        log.warning("security_feeds: %s missing JSON Feed items list; skipping", name)
        return []
    out: list[Signal] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_url = str(item.get("url") or item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        if not item_url or not title:
            continue
        summary = str(item.get("summary") or item.get("content_text") or "").strip()
        published = str(item.get("date_published") or item.get("date_modified") or "").strip()
        item_tags = [str(t) for t in item.get("tags", []) if isinstance(t, str)] if isinstance(item.get("tags"), list) else []
        out.append(
            _make_signal(
                url=item_url,
                title=title,
                summary=summary,
                feed_cfg=feed_cfg,
                published=published,
                extra_tags=item_tags,
            )
        )
        if len(out) >= limit:
            break
    return out


def _fetch_rss(feed_cfg: dict, limit: int) -> list[Signal]:
    url = str(feed_cfg.get("url", "")).strip()
    name = str(feed_cfg.get("name", url))
    if not url:
        return []
    resp = http_get(url)
    if resp.status_code in SKIP_STATUS_CODES:
        log.warning("security_feeds: %s returned HTTP %s; skipping", name, resp.status_code)
        return []
    if resp.status_code != 200:
        log.warning("security_feeds: %s returned unexpected HTTP %s; skipping", name, resp.status_code)
        return []
    parsed = feedparser.parse(resp.content)
    out: list[Signal] = []
    for entry in getattr(parsed, "entries", []):
        link = str(entry.get("link") or "").strip()
        title = str(entry.get("title") or "").strip()
        if not link or not title:
            continue
        summary = str(entry.get("summary") or entry.get("description") or "").strip()
        published = str(entry.get("published") or entry.get("updated") or "").strip()
        out.append(
            _make_signal(
                url=link,
                title=title,
                summary=summary,
                feed_cfg=feed_cfg,
                published=published,
            )
        )
        if len(out) >= limit:
            break
    return out


def _fetch_threatfox(feed_cfg: dict, limit: int) -> list[Signal]:
    """Fetch recent ThreatFox IOCs when an abuse.ch Auth-Key is configured.

    Since 2026-10-21 abuse.ch requires a free Auth-Key (https://auth.abuse.ch/) for
    ThreatFox API and export access. Without it, skip cleanly without hitting the wire.
    """
    import requests  # local import keeps module load light and matches repo style

    name = str(feed_cfg.get("name", "threatfox_api"))
    key_env = str(feed_cfg.get("auth_key_env") or "THREATFOX_AUTH_KEY").strip()
    auth_key = os.environ.get(key_env, "").strip()
    if not auth_key:
        log.warning("security_feeds: %s skipped (%s is not set)", name, key_env)
        return []
    url = str(feed_cfg.get("url") or THREATFOX_API_URL).strip()
    days = max(1, min(int(feed_cfg.get("days", 1)), 7))
    resp = requests.post(
        url,
        json={"query": "get_iocs", "days": days},
        headers={
            "User-Agent": "cerebro/0.1 (+https://github.com/stevengonsalvez/cerebro)",
            "Auth-Key": auth_key,
        },
        timeout=20,
    )
    if resp.status_code in SKIP_STATUS_CODES:
        log.warning("security_feeds: %s returned HTTP %s; skipping", name, resp.status_code)
        return []
    if resp.status_code != 200:
        log.warning("security_feeds: %s returned unexpected HTTP %s; skipping", name, resp.status_code)
        return []
    try:
        payload = resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        log.warning("security_feeds: %s returned invalid JSON (%s); skipping", name, exc)
        return []
    if not isinstance(payload, dict) or payload.get("query_status") != "ok":
        log.warning("security_feeds: %s query_status=%r; skipping", name, payload.get("query_status") if isinstance(payload, dict) else None)
        return []
    out: list[Signal] = []
    for row in payload.get("data") or []:
        if not isinstance(row, dict):
            continue
        ioc_id = str(row.get("id") or "").strip()
        ioc_val = str(row.get("ioc") or "").strip()
        malware = str(row.get("malware_printable") or row.get("malware") or "unknown malware").strip()
        threat_type = str(row.get("threat_type_desc") or row.get("threat_type") or "IOC").strip()
        if not ioc_val:
            continue
        link = f"https://threatfox.abuse.ch/ioc/{ioc_id}/" if ioc_id else "https://threatfox.abuse.ch/"
        title = f"ThreatFox IOC: {malware} ({threat_type})"
        summary = f"Indicator {ioc_val} (type: {row.get('ioc_type', 'unknown')}, confidence: {row.get('confidence_level', 'n/a')}%)."
        row_tags = [str(t) for t in (row.get("tags") or []) if isinstance(t, str)] if isinstance(row.get("tags"), list) else []
        out.append(
            _make_signal(
                url=link,
                title=title,
                summary=summary,
                feed_cfg={**feed_cfg, "url": url},
                published=str(row.get("first_seen") or ""),
                extra_tags=row_tags,
                extra_meta={"ioc_type": row.get("ioc_type", ""), "confidence": row.get("confidence_level")},
            )
        )
        if len(out) >= limit:
            break
    return out


HANDLERS = {
    "json_feed": _fetch_json_feed,
    "rss": _fetch_rss,
    "threatfox_api": _fetch_threatfox,
}


def fetch(cfg: dict, settings) -> list[Signal]:
    """Fetch bounded security and threat-intel signals from configured feeds.

    Each feed is isolated: disabled entries, missing credentials, HTTP 401/403/404/410/429
    responses, and parse/network errors skip that feed without aborting the run.
    """
    feeds = cfg.get("feeds") or []
    if not isinstance(feeds, list):
        return []
    default_limit = _bounded_limit(cfg.get("per_feed_limit", DEFAULT_LIMIT))
    delay_s = max(0.0, float(cfg.get("request_delay_s", DEFAULT_DELAY_S)))
    out: list[Signal] = []
    seen_attempted = 0
    for feed_cfg in feeds:
        if not isinstance(feed_cfg, dict) or not feed_cfg.get("enabled", True):
            continue
        kind = str(feed_cfg.get("kind", "rss")).strip()
        handler = HANDLERS.get(kind)
        name = str(feed_cfg.get("name", kind))
        if handler is None:
            log.warning("security_feeds: unknown kind %r for %s; skipping", kind, name)
            continue
        if seen_attempted > 0 and delay_s > 0:
            time.sleep(delay_s)
        seen_attempted += 1
        limit = _bounded_limit(feed_cfg.get("limit", default_limit), default_limit)
        try:
            out.extend(handler(feed_cfg, limit))
        except Exception as exc:  # noqa: BLE001 (isolate per-feed failures)
            log.warning("security_feeds: %s failed (%s: %s); skipping", name, type(exc).__name__, exc)
    return out
