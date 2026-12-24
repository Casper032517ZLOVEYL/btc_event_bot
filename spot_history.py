"""Public BTC spot trade history for training only. Never creates live observations."""

import argparse
import gzip
import http.client
import json
import math
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

from . import gate_price_model as price, spot_flow as flow
from .gate_shadow import BOOKS, unpack, valid_book
from .storage import DEFAULT_GATE_DB

HOSTS = {"gate": "api.gateio.ws", "okx": "openapi.okx.com"}
LAG_MS = 1000
LOOKBACK = 40
HORIZON = 65


class ArchiveError(Exception):
    pass


class Client:
    def __init__(self, cache):
        self.cache = cache
        cache.mkdir(exist_ok=True, parents=True, mode=0o700)
        self.local = threading.local()
        self.lock = threading.Lock()
        self.next = defaultdict(float)

    def get(self, venue, params):
        host = HOSTS[venue]
        url = ("/api/v4/spot/trades?" if venue == "gate" else "/api/v5/market/history-trades?") + urlencode(params)
        key = venue + "-" + "-".join(str(v) for v in params.values()) + ".json.gz"
        path = self.cache / key
        if path.exists():
            return json.loads(gzip.decompress(path.read_bytes()))
        if not hasattr(self.local, "connections"):
            self.local.connections = {}
        for attempt in range(4):
            with self.lock:
                now = time.monotonic()
                wait = max(0, self.next[venue] - now)
                self.next[venue] = now + wait + .17
            time.sleep(wait)
            conn = self.local.connections.get(host)
            if not conn:
                conn = http.client.HTTPSConnection(host, timeout=10)
                self.local.connections[host] = conn
            try:
                conn.request("GET", url, headers={"Accept": "application/json", "User-Agent": "BTCEventPaperBot/1.0"})
                response = conn.getresponse()
                body = response.read()
                if response.status == 429:
                    with self.lock:
                        self.next[venue] = max(self.next[venue], time.monotonic() + 10)
                    raise OSError("429")
                if response.status >= 500:
                    raise OSError(str(response.status))
                if response.status != 200:
                    raise ArchiveError(f"{venue} HTTP {response.status}")
                result = json.loads(body)
                if venue == "okx":
                    if result.get("code") == "50011":
                        raise OSError("rate limit")
                    if result.get("code") != "0":
                        raise ArchiveError(f"OKX {result.get('code')}")
                    result = result["data"]
                if not isinstance(result, list):
                    raise ArchiveError("unexpected response")
                if result:
                    tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
                    tmp.write_bytes(gzip.compress(json.dumps(result).encode()))
                    tmp.replace(path)
                return result
            except (OSError, http.client.HTTPException, ValueError) as exc:
                self.local.connections.pop(host, None)
                conn.close()
                if attempt == 3:
                    raise ArchiveError(f"{venue} {type(exc).__name__}") from exc
                time.sleep(1 << attempt)


def gate_page(client, at):
    return client.get("gate", {"currency_pair":"BTC_USDT", "from":at-LOOKBACK,
                                "to":at+HORIZON, "limit":1000})


def okx_page(client, at):
    return client.get("okx", {"instId":"BTC-USDT", "type":2, "after":at*1000-LAG_MS, "limit":100})


def candidates(db, before):
    first_live = db.execute("SELECT min(start) FROM gate_spot_flow WHERE version=?", (flow.VERSION,)).fetchone()[0]
    for r in db.execute(BOOKS, (before,)):
        if first_live is not None and r["start"] >= first_live:
            continue
        if unpack(r) is not None and valid_book(r["at"], r["payload"]):
            yield r


def parse_page(venue, rows):
    result = {}
    for r in rows:
        if r["side"] not in ("buy", "sell"):
            raise ArchiveError("side")
        if venue == "gate":
            if r["currency_pair"] != "BTC_USDT":
                raise ArchiveError("symbol")
            uid, ms = int(r["id"]), int(Decimal(r["create_time_ms"]))
            px, size = float(r["price"]), float(r["amount"])
        else:
            if r["instId"] != "BTC-USDT":
                raise ArchiveError("symbol")
            uid, ms = int(r["tradeId"]), int(r["ts"])
            px, size = float(r["px"]), float(r["sz"])
        if not (uid > 0 and 0 < px < 1e8 and 0 < size < 1e7):
            raise ArchiveError("invalid trade")
        value = (ms, px, size, r["side"] == "buy")
        if uid in result and result[uid] != value:
            raise ArchiveError("conflicting trade")
        result[uid] = value
    return result


def historical_tape(client, venue, at):
    # Gate may return rows after 'at'. Never include them in an observation.
    cutoff = at*1000 - LAG_MS
    start = at*1000 - flow.WINDOW_MS
    rows = gate_page(client, at) if venue == "gate" else okx_page(client, at)
    parsed = parse_page(venue, rows)
    if venue == "gate" and len(rows) == 1000 and min(t[0] for t in parsed.values()) > start:
        rows = client.get("gate", {"currency_pair": "BTC_USDT", "from": at-LOOKBACK, "to": at, "limit": 1000})
        parsed = parse_page(venue, rows)
    if venue == "okx":
        for _ in range(20):
            if not parsed or min(t[0] for t in parsed.values()) <= start:
                break
            cursor = min(parsed)
            more = parse_page("okx", client.get("okx", {"instId":"BTC-USDT", "type":1,
                                                         "after":cursor, "limit":100}))
            if not more or max(more) >= cursor:
                raise ArchiveError("okx page")
            parsed.update(more)
    if not parsed:
        return []
    if venue == "gate" and max(t[0] for t in parsed.values()) >= (at+HORIZON+1)*1000:
        raise ArchiveError("gate time range")
    if venue == "okx" and max(t[0] for t in parsed.values()) > cutoff:
        raise ArchiveError("okx time range")
    ordered = sorted((uid, t) for uid, t in parsed.items() if t[0] < cutoff)
    if any(b != a+1 or x[0] > y[0] for (a,x),(b,y) in zip(ordered,ordered[1:])):
        raise ArchiveError(venue + " gap")
    return [(uid,*trade) for uid,trade in ordered]


def historical_summary(tape, at):
    start = at*1000 - flow.WINDOW_MS
    prior = [t for t in tape if t[1] <= start]
    active = [t for t in tape if start < t[1] < at*1000 - LAG_MS]
    if not prior or not active:
        return None
    anchor, last = prior[-1], active[-1]
    if start-anchor[1] > flow.MAX_AGE_MS or at*1000-last[1] > flow.MAX_AGE_MS:
        return None
    return (last[1], sum(t[3] for t in active if t[4]), sum(t[3] for t in active if not t[4]),
            last[2], 1e4*math.log(last[2]/anchor[2]), anchor[0], last[0], len(active))


def match(client, at):
    g = historical_summary(historical_tape(client, "gate", at), at)
    if not g:
        return None, "gate_coverage"
    o = historical_summary(historical_tape(client, "okx", at), at)
    if not o:
        return None, "okx_coverage"
    if abs(g[0]-o[0]) > flow.MAX_SKEW_MS:
        return None, "skew"
    return (g[0], o[0], g[1], g[2], o[1], o[2], g[3], o[3], g[4], o[4],
            1e4*math.log(g[3]/o[3]), *g[5:], *o[5:]), None


def round_inputs(db, before, count):
    """Freeze the first valid preview before examining order flow or outcomes."""
    from itertools import groupby, islice

    forecasts = {(r["start"], r["event_id"], r["at"]):r for r in db.execute(
        """SELECT start,event_id,at,up,trained_through FROM gate_price_forecasts
           WHERE version=? AND trained_through<at AND at<?""", (price.VERSION,before))}
    groups = groupby(candidates(db, before), key=lambda r: r["start"])
    previews = [next(group) for _,group in islice(groups,count)]
    rounds = list(db.execute(price.TRAINING, (before,)))[::-1]
    if not rounds:
        return
    paths = price.paths_since(db, rounds[0]["start"], before)
    examples = list(price.training_examples(rounds,paths))
    for r in previews:
        start, eid, at = r["start"], r["event_id"], r["at"]
        live = forecasts.get((start,eid,at))
        if live:
            yield (eid,start,at,"recorded",live["trained_through"],live["up"])
            continue
        # Only complete rounds whose outcome predated this round's mid-window.
        model = price.fit_price_model(rounds, examples, start+60)
        if model:
            q = unpack(r)
            up = model.predict(start,at,float(q.target),float(q.twap),paths.get(eid,()))
            if up is not None:
                yield (eid,start,at,"replayed",model.through,up)


def save(db, pairs, loaded_at):
    db.executescript(flow.HISTORY_SCHEMA)
    inserted = 0
    with db:
        for (eid,start,at,source,through,up), values in pairs:
            params = (flow.VERSION,price.VERSION,eid,start,at,loaded_at,LAG_MS,source,through,up,*values)
            inserted += db.execute("""INSERT INTO gate_flow_history
                SELECT """ + ",".join("?" for _ in params) + """
                WHERE EXISTS (SELECT 1 FROM gate_public_rounds g JOIN gate_public_previews b USING(event_id)
                    WHERE g.start=? AND g.event_id=? AND b.at=? AND g.final_price_verified=1
                    AND g.settlement IS NOT NULL AND g.official_outcome IN ('Up','Down')
                    AND g.settled_at>=g.start+300 AND g.settled_at<?)
                AND NOT EXISTS (SELECT 1 FROM gate_spot_flow WHERE version=? AND start=?)
                ON CONFLICT(version,price_version,start) DO NOTHING""",
                (*params,start,eid,at,loaded_at,flow.VERSION,start)).rowcount
    return inserted


def backfill(path, count):
    path = path.resolve()
    before = int(time.time())
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        inputs = list(round_inputs(db,before,count))
    print(f"Eligible BTC previews: {len(inputs)}", flush=True)
    client = Client(path.parent/"spot-history")

    def fetch(item):
        try:
            return match(client,item[2])
        except (ArchiveError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
            return None, str(exc) if isinstance(exc,ArchiveError) else "malformed"

    pairs = []
    skipped = Counter()
    with ThreadPoolExecutor(max_workers=10) as pool:
        for item,(values,reason) in zip(inputs,pool.map(fetch,inputs),strict=True):
            if values is None:
                skipped[reason] += 1
            else:
                pairs.append((item,values))
    with closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=10)) as db:
        db.row_factory = sqlite3.Row
        inserted = save(db, pairs, int(time.time()))
        training = flow.training_rows(db,time.time(),price.VERSION)
    print(json.dumps(dict(matched=len(pairs),inserted=inserted,skipped=skipped,
                          training=Counter(r["origin"] for r in training)),indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="回补 Gate 与 OKX 历史 BTC 现货成交，仅用于训练")
    parser.add_argument("--db",type=Path,default=DEFAULT_GATE_DB)
    parser.add_argument("--rounds",type=int,default=320)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 2000:
        parser.error("--rounds 必须在 1 至 2000 之间")
    backfill(args.db,args.rounds)
