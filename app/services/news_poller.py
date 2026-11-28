"""Server-side RSS poller. Browsers can't read most RSS feeds (no CORS headers); the server can."""
import logging
import re
from datetime import datetime, timezone
from time import mktime

import feedparser
import httpx
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.db import SessionLocal
from app.models import NewsItem, RefData
from app.services.parsing import cap, sha

log = logging.getLogger("chatgst.news")
GST_RE = re.compile(r"\b(gst|goods and services tax|igst|cgst|sgst|gstn|gstat|gst council|input tax credit|e-?way bill|cbic)\b", re.I)

# Standard browser UA — many sites/WAFs reject any User-Agent containing "bot" or "Feedfetcher"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, */*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}


def feed_urls(db) -> list[str]:
    return [r.data["url"] for r in db.scalars(select(RefData).where(RefData.kind == "news_feed"))]


def poll_once(max_per_feed: int = 30) -> dict:
    stats = {"feeds": 0, "ok": 0, "inserted_candidates": 0}
    with SessionLocal() as db:
        urls = feed_urls(db)
        stats["feeds"] = len(urls)
        rows = []
        with httpx.Client(timeout=15, follow_redirects=True, headers=_HEADERS) as c:
            for u in urls:
                try:
                    r = c.get(u)
                    r.raise_for_status()
                except httpx.HTTPStatusError as e:
                    log.warning("feed blocked %s: HTTP %s", u, e.response.status_code)
                    continue
                except httpx.HTTPError as e:
                    log.warning("feed failed %s: %s", u, type(e).__name__)
                    continue
                stats["ok"] += 1
                feed = feedparser.parse(r.content)
                src = cap(feed.feed.get("title", u), 200)
                for e in feed.entries[:max_per_feed]:
                    title, summ = e.get("title", ""), re.sub(r"<[^>]+>", " ", e.get("summary", ""))
                    if not GST_RE.search(f"{title} {summ}"):
                        continue
                    link = e.get("link", "")
                    ts = e.get("published_parsed") or e.get("updated_parsed")
                    pub = datetime.fromtimestamp(mktime(ts), tz=timezone.utc) if ts else None
                    rows.append(dict(title=cap(title, 500), url=cap(link, 1000), source=src, category="News",
                                     body=re.sub(r"\s+", " ", summ).strip()[:2000], published_at=pub,
                                     published_text=pub.strftime("%d %b %Y") if pub else "", verified=False,
                                     origin="rss", url_hash=sha("rss", link or title)))
        if rows:
            db.execute(insert(NewsItem).values(rows).on_conflict_do_nothing(index_elements=["url_hash"]))
            db.commit()
        stats["inserted_candidates"] = len(rows)
    log.info("news poll: %s", stats)
    return stats


def start_poller() -> BackgroundScheduler:
    s = BackgroundScheduler(timezone="UTC")
    s.add_job(poll_once, "interval", minutes=30, id="news", max_instances=1, coalesce=True)
    s.start()
    return s
