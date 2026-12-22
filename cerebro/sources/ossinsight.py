from __future__ import annotations

import logging

from ..models import Signal
from .base import http_get, now_iso

# Port of Horizon's ossinsight scraper: api.ossinsight.io ranked repos by STARS GAINED
# in a window. Note: OSSInsight permanently shut down its public API on 2026-12-04
# (HTTP 410 Gone, sunset header Fri, 04 Dec 2026 00:00:00 GMT). Kept behind a graceful
# 410 early-exit so enabling it never wastes requests or breaks the run.
API = "https://api.ossinsight.io/v1/trends/repos/"

log = logging.getLogger(__name__)


def fetch(cfg: dict, settings) -> list[Signal]:
    periods = cfg.get("period", "past_week")
    if isinstance(periods, str):
        periods = [periods]
    langs = cfg.get("languages") or ["All"]
    min_stars = cfg.get("min_stars", 0)
    out: list[Signal] = []
    seen: set[str] = set()
    for period in periods:
        for lang in langs:
            try:
                resp = http_get(API, params={"period": period, "language": lang})
                if resp.status_code == 410:
                    log.warning(
                        "ossinsight: API returned HTTP 410 Gone (shut down 2026-12-04); skipping"
                    )
                    return []
                if resp.status_code != 200:
                    continue
                rows = resp.json().get("data", {}).get("rows", [])
            except Exception:  # noqa: BLE001
                continue
            for row in rows:
                repo = row.get("repo_name")
                if not repo or repo in seen:
                    continue
                try:
                    stars = int(float(row.get("stars", 0) or 0))
                except (TypeError, ValueError):   # one malformed value must not drop the whole source
                    continue
                if stars < min_stars:
                    continue
                seen.add(repo)
                desc = (row.get("description") or "").strip()
                out.append(Signal(
                    url=f"https://github.com/{repo}",
                    title=f"{repo}: {desc}".strip().rstrip(":"), source="github",
                    captured=now_iso(),
                    meta={"repo": repo, "stars_gained": stars, "period": period,
                          "lang": row.get("language"), "ossinsight": True},
                ))
    out.sort(key=lambda s: s.meta.get("stars_gained", 0), reverse=True)
    return out[: cfg.get("max_items", 40)]
