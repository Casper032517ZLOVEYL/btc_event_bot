"""Track official macro headlines and test a BTC forecast adjustment prospectively."""

import gzip
import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from email.utils import parsedate_to_datetime
from threading import Lock
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from .gate_model import model_probability
from .gate_twap import MODEL_STAGES, MODEL_VERSION, PERIOD, TWAP_WINDOW

POLL_SECONDS = 60
EVENT_WINDOW = 30 * 60
MAX_FEED_BYTES = 512 * 1024
SOURCES = {
    "fed": ("美联储", "https://www.federalreserve.gov/feeds/press_monetary.xml",
            re.compile(r"\b(?:FOMC statement|monetary policy implementation|interest rate)\b", re.I)),
    "ecb": ("欧洲央行", "https://www.ecb.europa.eu/rss/press.html",
            re.compile(r"\b(?:monetary policy decisions|interest rate decision)\b", re.I)),
    "un": ("联合国新闻", "https://news.un.org/feed/subscribe/en/news/topic/peace-and-security/feed/rss.xml",
           re.compile(r"\b(?:ceasefire|sanctions|missile|airstrikes?|armed attack|blockade)\b", re.I)),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_macro_events (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    published_at INTEGER NOT NULL,
    first_seen_at REAL NOT NULL,
    eligible INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS gate_macro_event_publication ON gate_macro_events(published_at);
CREATE TABLE IF NOT EXISTS gate_macro_forecasts (
    event_id TEXT PRIMARY KEY REFERENCES gate_public_rounds(event_id),
    macro_id INTEGER NOT NULL REFERENCES gate_macro_events(id),
    at INTEGER NOT NULL,
    original REAL NOT NULL,
    adjusted REAL NOT NULL,
    market REAL NOT NULL
);
"""


def feed_items(raw, source):
    _, address, pattern = SOURCES[source]
    host = urlsplit(address).hostname
    root = ElementTree.fromstring(raw)
    channel = root.find("channel")
    if channel is None:
        raise ValueError("缺少 RSS channel")
    for item in channel.findall("item")[:100]:
        title = " ".join((item.findtext("title") or "").split())[:350]
        link = (item.findtext("link") or "").strip()
        try:
            parsed = urlsplit(link)
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
            if published.tzinfo is None or parsed.scheme != "https" or parsed.hostname != host or parsed.username:
                continue
        except (ValueError, TypeError, OverflowError):
            continue
        if title and len(link) <= 800:
            yield source, link, title, int(published.timestamp()), int(bool(pattern.search(title)))


def fetch_feed(source):
    # Retry a transient transport failure once without relaxing TLS validation.
    try:
        return _read_feed(source)
    except OSError:
        return _read_feed(source)


def _read_feed(source):
    request = Request(SOURCES[source][1], headers={
        "User-Agent": "BTCEventBot/1.0", "Accept": "application/rss+xml, application/xml",
    })
    with urlopen(request, timeout=7) as response:
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            with gzip.GzipFile(fileobj=response) as stream:
                raw = stream.read(MAX_FEED_BYTES + 1)
        else:
            raw = response.read(MAX_FEED_BYTES + 1)
    if len(raw) > MAX_FEED_BYTES:
        raise ValueError("RSS 超过大小限制")
    return list(feed_items(raw, source))


class GateMacro:
    def __init__(self, history):
        self.history = history
        self.lock = Lock()
        self.status = {source: {"name": cfg[0], "checked_at": None, "error": None} for source, cfg in SOURCES.items()}
        with closing(history.connect()) as db:
            db.executescript(SCHEMA)

    def save(self, items, seen):
        with closing(self.history.connect()) as db, db:
            db.executemany("""INSERT OR IGNORE INTO gate_macro_events
                (source,url,title,published_at,eligible,first_seen_at) VALUES (?,?,?,?,?,?)""",
                           [(*item, seen) for item in items])

    def run(self, stop):
        with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
            while not stop.is_set():
                pending = {pool.submit(fetch_feed, source): source for source in SOURCES}
                for future in as_completed(pending):
                    source = pending[future]
                    now = time.time()
                    error = None
                    try:
                        self.save(future.result(), now)
                    except (OSError, ValueError, ElementTree.ParseError, sqlite3.Error) as exc:
                        error = str(exc)[:160]
                    with self.lock:
                        self.status[source] = {"name": SOURCES[source][0], "checked_at": int(now), "error": error}
                stop.wait(POLL_SECONDS)

    def record(self, db, event_id, quote):
        if (quote.stage != MODEL_STAGES[1] or not (quote.up_available or quote.down_available)
                or db.execute("SELECT 1 FROM gate_macro_forecasts WHERE event_id=?", (event_id,)).fetchone()):
            return
        event = db.execute("""SELECT id FROM gate_macro_events WHERE eligible=1
            AND published_at BETWEEN ? AND ? AND first_seen_at<=?
            ORDER BY published_at DESC, id DESC LIMIT 1""",
                           (quote.at - EVENT_WINDOW, quote.at, quote.at)).fetchone()
        if not event:
            return
        saved = db.execute("SELECT payload FROM report WHERE id=1").fetchone()
        if not saved:
            return
        report = json.loads(saved["payload"])
        stage = report["stages"].get("middle", {})
        if report["version"] != MODEL_VERSION or not stage.get("ready") or stage["validation_end"] >= quote.at:
            return
        prior = db.execute("""SELECT twap FROM quotes WHERE start=? AND at>=? AND at<? AND source='gate-preview'
                             ORDER BY at LIMIT 1""", (quote.start, quote.at - TWAP_WINDOW, quote.at)).fetchone()
        prior_quote = replace(quote, twap=Decimal(prior[0])) if prior else None
        original = model_probability(stage.get("model_kind", "original"), stage["weights"], quote.features(prior_quote))
        market = quote.market_up
        adjusted = (original + market) / 2
        db.execute("INSERT OR IGNORE INTO gate_macro_forecasts VALUES (?,?,?,?,?,?)",
                   (event_id, event["id"], quote.at, original, adjusted, market))

    def state(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            status = dict(self.status)
        with closing(self.history.connect()) as db:
            news = db.execute("""SELECT source,title,url,published_at,first_seen_at,eligible
                FROM (SELECT *, row_number() OVER (PARTITION BY source ORDER BY published_at DESC) AS rank
                      FROM gate_macro_events WHERE published_at<=?)
                WHERE rank<=2 OR (eligible=1 AND published_at>=? AND first_seen_at<=?)
                ORDER BY published_at DESC, source""", (now, now-EVENT_WINDOW, now)).fetchall()
            forecasts = db.execute("""SELECT f.*, r.official_outcome FROM gate_macro_forecasts f
                JOIN gate_public_rounds r USING(event_id)
                WHERE r.official_outcome IN ('Up','Down') AND r.settled_at BETWEEN r.start+? AND ?""",
                                   (PERIOD, now)).fetchall()
            pending = db.execute("SELECT count(*) FROM gate_macro_forecasts").fetchone()[0] - len(forecasts)
        stats = {}
        for key in ("original", "adjusted", "market"):
            hits = sum(row[key] != .5 and (row[key] > .5) == (row["official_outcome"] == "Up")
                       for row in forecasts)
            brier = sum((row[key] - (row["official_outcome"] == "Up")) ** 2 for row in forecasts)
            stats[key] = {"hits": hits, "brier": round(brier / len(forecasts), 6) if forecasts else None}
        events = [{**dict(row), "source": SOURCES[row["source"]][0], "eligible": bool(row["eligible"])} for row in news]
        return {"sources": list(status.values()), "events": events, "paired": len(forecasts), "pending": pending,
                "event_count": len({row["macro_id"] for row in forecasts}), "stats": stats}
