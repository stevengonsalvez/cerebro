from __future__ import annotations

from . import (
    crackscan, github_devs, github_search, github_trending, gmail, hackernews,
    ossinsight, reddit, reddit_users, rss, security_feeds, seed_urls, showhn, swipe,
    x_twitter_cli, yclaunches, ycrfs,
)

# name -> fetch(cfg, settings) -> list[Signal]
SOURCES = {
    "hackernews": hackernews.fetch,
    "showhn": showhn.fetch,
    "yc_launches": yclaunches.fetch,
    "yc_rfs": ycrfs.fetch,
    "reddit": reddit.fetch,
    "reddit_users": reddit_users.fetch,
    "github_trending": github_trending.fetch,
    "github_devs": github_devs.fetch,
    "github_search": github_search.fetch,
    "ossinsight": ossinsight.fetch,
    "rss": rss.fetch,
    "security_feeds": security_feeds.fetch,
    "seed_urls": seed_urls.fetch,
    "swipe": swipe.fetch,
    "gmail": gmail.fetch,
    "x": x_twitter_cli.fetch,
    "crackscan": crackscan.fetch,
}
