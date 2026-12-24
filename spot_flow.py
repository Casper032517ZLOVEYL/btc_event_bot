"""Public BTC-USDT taker flow, aligned by receipt time to Gate TWAP previews."""

import json
import math
import time
from collections import deque
from dataclasses import dataclass
from threading import Lock

from .market import FeedError, number
from .signals import Example, fit, probability

URLS = {"gate": "wss://api.gateio.ws/ws/v4/", "okx": "wss://ws.okx.com/ws/v5/public"}
OKX_CHANNEL = {"channel": "trades", "instId": "BTC-USDT"}
VERSION = "twap-spot-flow-v1"
WINDOW_MS = 30_000
MAX_AGE_MS = 6_000
MAX_SKEW_MS = 3_000
MIN_TRAINING = 200
HISTORY_LIMIT = 288
HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_flow_history (
    version TEXT NOT NULL, price_version TEXT NOT NULL, event_id TEXT NOT NULL,
    start INTEGER NOT NULL, at INTEGER NOT NULL CHECK(at-start BETWEEN 60 AND 239),
    loaded_at INTEGER NOT NULL CHECK(loaded_at >= start+300),
    lag_ms INTEGER NOT NULL CHECK(lag_ms>=0),
    price_source TEXT NOT NULL CHECK(price_source IN ('recorded','replayed')),
    price_through INTEGER NOT NULL CHECK(price_through<at), up REAL NOT NULL CHECK(up>0 AND up<1),
    gate_ms INTEGER NOT NULL, okx_ms INTEGER NOT NULL,
    gate_buy REAL NOT NULL,gate_sell REAL NOT NULL,okx_buy REAL NOT NULL,okx_sell REAL NOT NULL,
    gate_px REAL NOT NULL,okx_px REAL NOT NULL,gate_move_bp REAL NOT NULL,okx_move_bp REAL NOT NULL,
    spread_bp REAL NOT NULL,
    gate_anchor INTEGER NOT NULL,gate_last INTEGER NOT NULL,gate_count INTEGER NOT NULL,
    okx_anchor INTEGER NOT NULL,okx_last INTEGER NOT NULL,okx_count INTEGER NOT NULL,
    CHECK(gate_last-gate_anchor=gate_count AND gate_count>0),
    CHECK(okx_last-okx_anchor=okx_count AND okx_count>0),
    CHECK(gate_ms<at*1000-lag_ms AND okx_ms<at*1000-lag_ms),
    CHECK(gate_buy>=0 AND gate_sell>=0 AND gate_buy+gate_sell>0),
    CHECK(okx_buy>=0 AND okx_sell>=0 AND okx_buy+okx_sell>0),
    PRIMARY KEY(version,price_version,start)
);
"""
SCHEMA = HISTORY_SCHEMA + """
CREATE TABLE IF NOT EXISTS gate_spot_flow (
    version TEXT NOT NULL, event_id TEXT NOT NULL, start INTEGER NOT NULL, at INTEGER NOT NULL,
    received_ms INTEGER NOT NULL CHECK(received_ms <= at * 1000),
    gate_ms INTEGER NOT NULL, okx_ms INTEGER NOT NULL,
    gate_buy REAL NOT NULL, gate_sell REAL NOT NULL, okx_buy REAL NOT NULL, okx_sell REAL NOT NULL,
    gate_px REAL NOT NULL, okx_px REAL NOT NULL,
    gate_move_bp REAL NOT NULL, okx_move_bp REAL NOT NULL, spread_bp REAL NOT NULL,
    PRIMARY KEY(version,start,at)
);
CREATE TABLE IF NOT EXISTS gate_flow_forecasts (
    version TEXT NOT NULL, event_id TEXT NOT NULL, start INTEGER NOT NULL, at INTEGER NOT NULL,
    trained_through INTEGER NOT NULL CHECK(trained_through < at),
    up REAL NOT NULL CHECK(up BETWEEN 0 AND 1), eligible_side TEXT,
    PRIMARY KEY(version,start,at)
);
"""


@dataclass(frozen=True)
class Trade:
    uid: int
    ms: int
    received: int
    price: float
    size: float
    buy: bool


def trades(venue, packet, received):
    if packet.get("event") == "error" or packet.get("error"):
        raise FeedError("现货订阅失败")
    if venue == "okx":
        if packet.get("arg") != OKX_CHANNEL:
            return
        for row in packet.get("data", []):
            if row.get("instId") == "BTC-USDT" and row.get("side") in ("buy", "sell"):
                yield Trade(int(row["tradeId"]), int(row["ts"]), received,
                            number(row["px"], .01, 1e8), number(row["sz"], 1e-12, 1e7),
                            row["side"] == "buy")
    elif venue == "gate" and packet.get("channel") == "spot.trades" and packet.get("event") == "update":
        row = packet["result"]
        if row.get("currency_pair") == "BTC_USDT" and row.get("side") in ("buy", "sell"):
            yield Trade(int(row["id"]), int(float(row["create_time_ms"])), received,
                        number(row["price"], .01, 1e8), number(row["amount"], 1e-12, 1e7),
                        row["side"] == "buy")


def aggregate(tape, end):
    # Integer Gate sampling seconds are rounded down. Exclude the rest of that
    # second, even if a newer message arrives before the database write.
    start = end - WINDOW_MS
    visible = [t for t in tape if t.received <= end and t.ms <= end]
    prior = [t for t in visible if t.ms <= start]
    current = [t for t in visible if t.ms > start]
    if not prior or not current:
        return
    anchor = max(prior, key=lambda t: (t.ms, t.uid))
    last = max(current, key=lambda t: (t.ms, t.uid))
    if start - anchor.ms > MAX_AGE_MS or end - last.ms > MAX_AGE_MS:
        return
    buy = sum(t.size for t in current if t.buy)
    sell = sum(t.size for t in current if not t.buy)
    return (last.ms, buy, sell, last.price, 1e4*math.log(last.price / anchor.price),
            max(t.received for t in [anchor, *current]))


class SpotFeed:
    def __init__(self):
        self.lock = Lock()
        self.tapes = {v: deque() for v in URLS}
        self.ids = {v: set() for v in URLS}

    def add(self, venue, trade):
        with self.lock:
            tape, ids = self.tapes[venue], self.ids[venue]
            while tape and tape[0].received < trade.received - 60_000:
                ids.discard(tape.popleft().uid)
            if trade.uid in ids or not -1000 <= trade.received - trade.ms <= MAX_AGE_MS:
                return
            tape.append(trade)
            ids.add(trade.uid)

    def snapshot(self, at):
        with self.lock:
            tapes = {v: list(self.tapes[v]) for v in URLS}
        g, o = (aggregate(tapes[v], at*1000) for v in ("gate", "okx"))
        if not g or not o or abs(g[0] - o[0]) > MAX_SKEW_MS:
            return
        return (max(g[5], o[5]), g[0], o[0], g[1], g[2], o[1], o[2], g[3], o[3],
                g[4], o[4], 1e4 * math.log(g[3] / o[3]))

    def record(self, db, event_id, q):
        values = self.snapshot(q.at)
        if values is None:
            return
        db.execute("INSERT OR IGNORE INTO gate_spot_flow VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (VERSION, event_id, q.start, q.at, *values))
        return db.execute("""SELECT * FROM gate_spot_flow WHERE version=? AND event_id=? AND start=? AND at=?""",
                          (VERSION, event_id, q.start, q.at)).fetchone()

    def run(self, venue, stop):
        try:
            import websocket
        except ImportError:
            print("现货流等待 websocket-client", flush=True)
            return
        delay = 1
        while not stop.is_set():
            connection = None
            try:
                connection = websocket.create_connection(URLS[venue], timeout=8)
                subscription = (dict(op="subscribe", args=[OKX_CHANNEL]) if venue == "okx" else
                                dict(time=int(time.time()), channel="spot.trades", event="subscribe",
                                     payload=["BTC_USDT"]))
                connection.send(json.dumps(subscription))
                connection.settimeout(1)
                last = time.monotonic()
                while not stop.is_set():
                    try:
                        message = connection.recv()
                        received = time.time_ns() // 1_000_000
                    except websocket.WebSocketTimeoutException:
                        if time.monotonic() - last > 18:
                            raise FeedError("现货成交超时")
                        continue
                    if not message:
                        raise FeedError("现货连接中断")
                    for trade in trades(venue, json.loads(message), received):
                        self.add(venue, trade)
                        last = time.monotonic()
                        delay = 1
            except (websocket.WebSocketException, FeedError, OSError, ValueError, TypeError,
                    KeyError, AttributeError, ArithmeticError) as exc:
                print(f"{venue} 现货流重新连接（{type(exc).__name__}）", flush=True)
            finally:
                with self.lock:
                    self.tapes[venue].clear()
                    self.ids[venue].clear()
                if connection is not None:
                    connection.close(timeout=.2)
            stop.wait(delay)
            delay = min(delay*2, 30)


def features(row):
    def imbalance(venue):
        buy, sell = row[venue+"_buy"], row[venue+"_sell"]
        return (buy-sell)/(buy+sell)
    return (imbalance("gate"), imbalance("okx"), math.tanh(row["gate_move_bp"]/5),
            math.tanh(row["okx_move_bp"]/5), math.tanh(row["spread_bp"]/3))


def price_offset(up):
    return math.log(up / (1-up))


@dataclass(frozen=True)
class FlowModel:
    through: int
    weights: tuple

    def predict(self, row, raw_up):
        if self.through >= row["at"] or row["received_ms"] > row["at"]*1000:
            return None
        return probability(self.weights, features(row), offset=price_offset(raw_up))


def training_rows(db, before, price_version):
    """One observation per verified event. Live data always takes precedence."""
    rows = db.execute("""SELECT f.*,p.up,g.settled_at,g.official_outcome,
          'live' AS origin,g.settled_at AS available_at
        FROM gate_spot_flow f JOIN gate_price_forecasts p USING(event_id,start,at)
        JOIN gate_public_rounds g USING(event_id,start)
        WHERE f.version=? AND p.version=? AND p.trained_through<f.at
          AND f.at-f.start BETWEEN 60 AND 239 AND f.received_ms<=f.at*1000
          AND g.final_price_verified=1 AND g.settlement IS NOT NULL
          AND g.official_outcome IN ('Up','Down') AND g.settled_at>=g.start+300 AND g.settled_at<?
        ORDER BY f.start DESC, f.at""", (VERSION, price_version, before))
    first = {}
    for row in rows:
        first.setdefault(row["start"], row)
        if len(first) == HISTORY_LIMIT:
            return list(first.values())
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_flow_history'").fetchone():
        history = db.execute("""SELECT h.*,g.settled_at,g.official_outcome,
                'history' AS origin,max(h.loaded_at,g.settled_at) AS available_at
            FROM gate_flow_history h JOIN gate_public_rounds g USING(event_id,start)
            JOIN gate_public_previews b USING(event_id,at)
            WHERE h.version=? AND h.price_version=? AND h.price_through<h.at
              AND h.loaded_at<? AND h.at*1000-min(h.gate_ms,h.okx_ms)<=?
              AND abs(h.gate_ms-h.okx_ms)<=? AND g.final_price_verified=1
              AND g.settlement IS NOT NULL AND g.official_outcome IN ('Up','Down')
              AND g.settled_at>=g.start+300 AND g.settled_at<?
            ORDER BY h.start DESC LIMIT ?""",
            (VERSION, price_version, before, MAX_AGE_MS, MAX_SKEW_MS, before, HISTORY_LIMIT))
        for row in history:
            first.setdefault(row["start"], row)
    return [first[k] for k in sorted(first, reverse=True)[:HISTORY_LIMIT]]


def fit_rows(rows):
    if len(rows) < MIN_TRAINING or len({r["official_outcome"] for r in rows}) < 2:
        return None
    samples = [Example(r["at"], features(r), float(r["official_outcome"]=="Up")) for r in rows]
    offsets = [price_offset(r["up"]) for r in rows]
    return FlowModel(max(r["available_at"] for r in rows), tuple(fit(samples, offsets=offsets, intercept=False)))


def train(db, before, price_version):
    return fit_rows(training_rows(db, before, price_version))
