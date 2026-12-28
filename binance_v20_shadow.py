"""V20 strict shadow collection: new-information features + a 200-sample gate.

Research only. This module records what was observable at each 7.5-minute entry
check, mirrors the existing ``interval_calls`` ledger without changing it, and
never places orders, opens a wallet, sends reminders or alters entry rules.

The shadow ledger lives in its own SQLite database derived from the main index
path (``btc-index.sqlite3`` -> ``btc-index.v20.sqlite3``). Missing data is
stored as NULL with an explicit coverage state; nothing is fabricated.
"""
from __future__ import annotations

import csv
import io
import json
import math
import sqlite3
import threading
import time
import urllib.request
import zipfile
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .binance_direction import VERSION as DIRECTION_VERSION
from .binance_intervals import ENTRY_INTERVAL
from .signals import accuracy

VERSION = "v20-shadow-20261227"
REQUIRED_SAMPLES = 200
# Wilson 95% lower bound required before the evidence gate can be called ready.
# Reaching ``ready`` still never releases live entries: this module has no path
# to entries, reminders or the ledger and always reports shadow_only=True.
MIN_LOWER = 0.60

DEPTH_LEVELS = 20
CAPTURE_WINDOW = 6.0

AGG_STREAM = "wss://data-stream.binance.vision/stream?streams=btcusdt@aggTrade"
ETH_STREAM = "wss://data-stream.binance.vision/stream?streams=ethusdt@kline_1m"
ETH_KLINES = "https://data-api.binance.vision/api/v3/klines?symbol=ETHUSDT&interval=1m&limit=30"
AGG_WINDOW = 300
AGG_RETENTION = 600
AGG_MAX_AGE = 45
LARGE_TRADE_USDT = 50_000.0
ETH_MAX_AGE = 90

FAPI_PREMIUM = "https://fapi.binance.com/fapi/v1/premiumIndex?symbol=BTCUSDT"
FAPI_OPEN_INTEREST = "https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT"
ARCHIVE_BASE = "https://data.binance.vision/data/futures/um"
ARCHIVE_TIMEOUT = 15
REST_TIMEOUT = 8
REST_REFRESH = 1800
REST_RETRY = 300
ARCHIVE_REFRESH = 6 * 3600

FEATURE_COLUMNS = (
    "index_price", "index_at", "book_at", "spot_at",
    "spot_price", "spot_index_spread", "spot_index_spread_bps",
    "pred_side", "pred_start", "candidate_up", "model_up", "model_version",
    "loc", "depth_buy", "spread", "depth_levels", "cvd", "flow_fast", "flow_slow",
    "eth_price", "eth_ret_1m", "eth_ret_5m", "eth_ret_15m", "eth_asof",
    "agg_net_1m", "agg_net_5m", "agg_buy_1m", "agg_sell_1m",
    "agg_large_net_1m", "agg_large_net_5m", "agg_large_share_5m",
    "agg_trades_1m", "agg_asof",
    "funding_rate", "funding_at", "funding_source",
    "basis", "basis_at", "basis_source",
    "oi", "oi_at", "oi_source",
    "coverage",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS v20_shadow(
    start INTEGER PRIMARY KEY,
    captured REAL,
    capture_source TEXT,
    entry REAL,
    entry_at REAL,
    settle REAL,
    settle_at REAL,
    side TEXT,
    actual TEXT,
    hit INTEGER,
    is_entry INTEGER NOT NULL DEFAULT 0,
    index_price REAL,
    index_at REAL,
    spot_price REAL,
    spot_index_spread REAL,
    spot_index_spread_bps REAL,
    pred_side TEXT,
    pred_start INTEGER,
    candidate_up REAL,
    model_up REAL,
    model_version TEXT,
    loc REAL,
    depth_buy REAL,
    spread REAL,
    depth_levels INTEGER,
    cvd REAL,
    flow_fast REAL,
    flow_slow REAL,
    eth_price REAL,
    eth_ret_1m REAL,
    eth_ret_5m REAL,
    eth_ret_15m REAL,
    eth_asof REAL,
    agg_net_1m REAL,
    agg_net_5m REAL,
    agg_buy_1m REAL,
    agg_sell_1m REAL,
    agg_large_net_1m REAL,
    agg_large_net_5m REAL,
    agg_large_share_5m REAL,
    agg_trades_1m INTEGER,
    agg_asof REAL,
    funding_rate REAL,
    funding_at REAL,
    funding_source TEXT,
    basis REAL,
    basis_at REAL,
    basis_source TEXT,
    oi REAL,
    oi_at REAL,
    oi_source TEXT,
    coverage TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS v20_shadow_entry ON v20_shadow(is_entry, start);
CREATE TABLE IF NOT EXISTS v20_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _num(value):
    """Finite float or None. Booleans and non-numeric junk become None."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _hit(entry, settle, side):
    actual = _actual(entry, settle)
    if actual in (None, "tie") or side not in ("up", "down"):
        return actual, None
    return actual, int(side == actual)


def _actual(entry, settle):
    entry, settle = _num(entry), _num(settle)
    if entry is None or settle is None:
        return None
    if settle > entry:
        return "up"
    if settle < entry:
        return "down"
    return "tie"


def _packet(packet):
    """Decode a raw websocket frame; dicts pass through for tests/callers."""
    if isinstance(packet, (bytes, bytearray, str)):
        return json.loads(packet)
    return packet


# ---------------------------------------------------------------------------
# Binance public aggTrade stream: aggressive flow and large orders
# ---------------------------------------------------------------------------

def parse_agg_trade(packet):
    """Parse one combined-stream aggTrade packet. Raises ValueError on junk."""
    if not isinstance(packet, dict):
        raise ValueError("aggTrade packet must be an object")
    if packet.get("stream") != "btcusdt@aggTrade":
        raise ValueError("Unexpected aggTrade stream")
    data = packet.get("data")
    if not isinstance(data, dict) or data.get("e") != "aggTrade" or data.get("s") != "BTCUSDT":
        raise ValueError("Unexpected aggTrade payload")
    price, qty, at_ms = _num(data.get("p")), _num(data.get("q")), _num(data.get("T"))
    if price is None or price <= 0 or qty is None or qty <= 0 or at_ms is None or at_ms <= 0:
        raise ValueError("Invalid aggTrade price/quantity/time")
    if type(data.get("m")) is not bool:
        raise ValueError("Invalid aggTrade maker flag")
    # m=True means the buyer was the maker: the aggressor sold into the bid.
    side = "sell" if data["m"] else "buy"
    notional = price * qty
    return dict(
        at=at_ms / 1000.0, price=price, qty=qty, notional=notional,
        side=side, signed=(-notional if side == "sell" else notional),
    )


class AggFlow:
    """Rolling 1m/5m aggressive flow and >= $50k large-order statistics."""

    def __init__(self, large_usdt=LARGE_TRADE_USDT):
        self.large_usdt = float(large_usdt)
        self.lock = threading.Lock()
        self.trades = deque()
        self.last_at = None
        self.error = None
        self.parse_errors = 0

    def ingest(self, packet, now=None):
        trade = parse_agg_trade(_packet(packet))
        now = trade["at"] if now is None else float(now)
        cutoff = max(now, trade["at"]) - AGG_RETENTION
        with self.lock:
            if trade["at"] < now - AGG_RETENTION:
                return trade
            self.trades.append(dict(trade,received=now))
            while self.trades and self.trades[0]["at"] < cutoff:
                self.trades.popleft()
            if self.last_at is None or trade["at"] > self.last_at:
                self.last_at = trade["at"]
            self.error = None
        return trade

    def _window(self, now, seconds):
        cutoff = now - seconds
        return [t for t in self.trades if cutoff <= t["at"] <= now and t["received"]<=now]

    @staticmethod
    def _sums(trades):
        buy = sum(t["notional"] for t in trades if t["side"] == "buy")
        sell = sum(t["notional"] for t in trades if t["side"] == "sell")
        return buy, sell

    def snapshot(self, now):
        now = float(now)
        with self.lock:
            one = self._window(now, 60)
            five = self._window(now, AGG_WINDOW)
            last = max((t["at"] for t in five), default=None)
            if last is None or now - last > AGG_MAX_AGE:
                return None
        if not one and not five:
            return None
        large = [t for t in five if t["notional"] >= self.large_usdt]
        lb, ls = self._sums(large)
        b1, s1 = self._sums(one)
        b5, s5 = self._sums(five)
        total5 = b5 + s5
        large_total = lb + ls
        return dict(
            net_1m=b1 - s1, net_5m=b5 - s5, buy_1m=b1, sell_1m=s1,
            large_net_1m=sum(t["signed"] for t in one if t["notional"] >= self.large_usdt),
            large_net_5m=lb - ls,
            large_share_5m=(large_total / total5) if total5 else None,
            large_ratio_5m=((lb - ls) / large_total) if large_total else None,
            trades_1m=len(one), trades_5m=len(five), asof=last,
        )

    def status(self, now):
        now = float(now)
        with self.lock:
            last = self.last_at
        if last is not None and 0 <= now - last <= AGG_MAX_AGE:
            state = "ok"
        elif last is not None:
            state = "stale"
        else:
            state = "unavailable"
        return {"status": state, "last_at": last, "error": self.error,
                "parse_errors": self.parse_errors, "large_usdt": self.large_usdt}


# ---------------------------------------------------------------------------
# ETHUSDT kline stream / REST seed: 1m, 5m and 15m returns
# ---------------------------------------------------------------------------

def parse_eth_kline(packet):
    """Parse one ethusdt@kline_1m combined-stream packet."""
    if not isinstance(packet, dict):
        raise ValueError("kline packet must be an object")
    if packet.get("stream") != "ethusdt@kline_1m":
        raise ValueError("Unexpected ETH kline stream")
    data = packet.get("data")
    if not isinstance(data, dict) or data.get("e") != "kline" or data.get("s") != "ETHUSDT":
        raise ValueError("Unexpected ETH kline payload")
    k = data.get("k")
    if not isinstance(k, dict):
        raise ValueError("Missing ETH kline")
    open_ms, close = _num(k.get("t")), _num(k.get("c"))
    event = _num(data.get("E"))
    if open_ms is None or open_ms <= 0 or close is None or close <= 0 or event is None or event <= 0:
        raise ValueError("Invalid ETH kline values")
    if int(open_ms) % 60_000:
        raise ValueError("ETH kline not minute aligned")
    return dict(minute=int(open_ms) // 1000, at=event / 1000.0, price=close, closed=bool(k.get("x")))


class EthFeed:
    """Rolling minute closes for ETHUSDT, seeded by REST and updated by WS."""

    def __init__(self):
        self.lock = threading.Lock()
        self.closes = {}
        self.at = None
        self.error = None
        self.parse_errors = 0

    def seed(self, klines, now=None):
        if not isinstance(klines, list) or len(klines) < 2:
            raise ValueError("Empty ETH klines")
        parsed = {}
        for row in klines:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                raise ValueError("Bad ETH kline row")
            open_ms, close = _num(row[0]), _num(row[4])
            if open_ms is None or open_ms <= 0 or close is None or close <= 0 or int(open_ms) % 60_000:
                raise ValueError("Bad ETH kline values")
            parsed[int(open_ms) // 1000] = close
        now = time.time() if now is None else float(now)
        with self.lock:
            self.closes.update(parsed)
            self.at = now
            self.error = None
        return len(parsed)

    def ingest(self, packet, now=None):
        row = parse_eth_kline(_packet(packet))
        with self.lock:
            self.closes[row["minute"]] = row["price"]
            if self.at is None or row["at"] >= self.at:
                self.at = row["at"]
            cutoff = int(row["at"]) // 60 * 60 - 3600
            self.closes = {t: p for t, p in self.closes.items() if t >= cutoff}
            self.error = None
        return row

    def _snapshot(self, now, max_age=ETH_MAX_AGE):
        now = float(now)
        with self.lock:
            at, closes = self.at, dict(self.closes)
        if not closes or at is None or not 0 <= now - at <= max_age:
            return None
        anchor = int(now) // 60 * 60
        candidates = [t for t in closes if t <= anchor]
        if not candidates:
            return None
        anchor = max(candidates)
        price = closes[anchor]
        if price is None or price <= 0:
            return None

        def ret(minutes):
            base = closes.get(anchor - minutes * 60)
            if base is None or base <= 0:
                return None
            value = price / base - 1.0
            return value if math.isfinite(value) else None

        return dict(price=price, ret_1m=ret(1), ret_5m=ret(5), ret_15m=ret(15), asof=at)

    def snapshot(self, now):
        return self._snapshot(now)

    def status(self, now):
        now = float(now)
        with self.lock:
            at, count = self.at, len(self.closes)
        if at is not None and count and 0 <= now - at <= ETH_MAX_AGE:
            state = "ok"
        elif at is not None and count:
            state = "stale"
        else:
            state = "unavailable"
        return {"status": state, "last_at": at, "error": self.error,
                "parse_errors": self.parse_errors}


# ---------------------------------------------------------------------------
# Funding rate / basis / open interest
# ---------------------------------------------------------------------------

def _fetch(url, timeout=ARCHIVE_TIMEOUT):
    request = urllib.request.Request(url, headers={"User-Agent": "btc-event-bot-v20-shadow/1"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _zip_rows(data):
    if not data:
        raise ValueError("Empty archive")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = [name for name in archive.namelist() if name.lower().endswith(".csv")]
            if not names:
                raise ValueError("Archive has no CSV")
            with archive.open(names[0]) as stream:
                rows = list(csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig")))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Bad zip: {exc}") from exc
    if not rows:
        raise ValueError("Archive CSV is empty")
    return rows


def parse_metrics_zip(data, now=None):
    """Latest (create_time, sum_open_interest) from a daily metrics archive."""
    best = None
    for row in _zip_rows(data):
        try:
            at = datetime.strptime((row.get("create_time") or "").strip(), "%Y-%m-%d %H:%M:%S")
            at = at.replace(tzinfo=timezone.utc).timestamp()
            value = float(row.get("sum_open_interest"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value <= 0:
            continue
        if now is not None and at > float(now):
            continue
        if best is None or at > best[0]:
            best = (at, value)
    if best is None:
        raise ValueError("No open interest rows")
    return best


def parse_premium_zip(data, now=None):
    """Latest (open_time, premium index close) from daily premiumIndexKlines."""
    best = None
    for row in _zip_rows(data):
        try:
            at = float(row.get("open_time")) / 1000.0
            value = float(row.get("close"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(at) or not math.isfinite(value) or at <= 0:
            continue
        if now is not None and at > float(now):
            continue
        if best is None or at > best[0]:
            best = (at, value)
    if best is None:
        raise ValueError("No premium index rows")
    return best


def parse_funding_zip(data, now=None):
    """Latest (calc_time, last_funding_rate) from a monthly fundingRate archive."""
    best = None
    for row in _zip_rows(data):
        try:
            at = float(row.get("calc_time")) / 1000.0
            value = float(row.get("last_funding_rate"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(at) or not math.isfinite(value) or at <= 0:
            continue
        if now is not None and at > float(now):
            continue
        if best is None or at > best[0]:
            best = (at, value)
    if best is None:
        raise ValueError("No funding rows")
    return best


class MarketContext:
    """Funding/basis/OI collector.

    Tries public futures REST first. When the region blocks it (HTTP 451),
    falls back to data.binance.vision archives and records the exact source,
    timestamp and lag. Values remain None when neither source is available.
    Basis is a relative premium rate: (mark-index)/index from REST, or the
    premiumIndexKlines close from the daily archive.
    """

    def __init__(self, fetch=None):
        self.fetch = fetch or _fetch
        self.lock = threading.Lock()
        self.funding = self.funding_at = self.funding_source = None
        self.basis = self.basis_at = self.basis_source = None
        self.oi = self.oi_at = self.oi_source = None
        self.errors = {}
        self.rest_error = None
        self.updated_at = None
        self._fetched = {}

    def _values(self):
        with self.lock:
            return {
                key: (getattr(self, key), getattr(self, key + "_at"), getattr(self, key + "_source"))
                for key in ("funding", "basis", "oi")
            }

    def _daily(self, key, now):
        last = ValueError("archive unavailable")
        for lag in (1, 2, 3):
            date = datetime.fromtimestamp(now - lag * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
            if key == "oi":
                url = f"{ARCHIVE_BASE}/daily/metrics/BTCUSDT/BTCUSDT-metrics-{date}.zip"
            else:
                url = f"{ARCHIVE_BASE}/daily/premiumIndexKlines/BTCUSDT/1m/BTCUSDT-1m-{date}.zip"
            try:
                data = self.fetch(url, ARCHIVE_TIMEOUT)
                at, value = (parse_metrics_zip if key == "oi" else parse_premium_zip)(data, now)
                return value, at, f"archive:{date}"
            except Exception as exc:  # noqa: BLE001 - one bad date must not stop others
                last = exc
        raise last

    def _funding_archive(self, now):
        current = datetime.fromtimestamp(now, tz=timezone.utc)
        last = ValueError("funding archive unavailable")
        for back in (0, 1, 2):
            year, month = current.year, current.month - back
            while month <= 0:
                month += 12
                year -= 1
            label = f"{year:04d}-{month:02d}"
            url = f"{ARCHIVE_BASE}/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-{label}.zip"
            try:
                data = self.fetch(url, ARCHIVE_TIMEOUT)
                at, value = parse_funding_zip(data, now)
                return value, at, f"archive:{label}"
            except Exception as exc:  # noqa: BLE001
                last = exc
        raise last

    def refresh(self, now=None):
        now = time.time() if now is None else float(now)
        result, errors, rest_error = {}, {}, None
        try:
            payload = json.loads(self.fetch(FAPI_PREMIUM, REST_TIMEOUT))
            mark = _num(payload.get("markPrice"))
            index = _num(payload.get("indexPrice"))
            rate = _num(payload.get("lastFundingRate"))
            if rate is not None:
                result["funding"] = (rate, now, "rest")
            if mark is not None and index is not None and index > 0:
                result["basis"] = ((mark - index) / index, now, "rest")
        except Exception as exc:  # noqa: BLE001 - expected in restricted regions
            rest_error = f"{type(exc).__name__}: {str(exc)[:120]}"
            errors["funding"] = f"rest: {rest_error}"
            errors["basis"] = f"rest: {rest_error}"
        try:
            payload = json.loads(self.fetch(FAPI_OPEN_INTEREST, REST_TIMEOUT))
            value = _num(payload.get("openInterest"))
            if value is not None and value > 0:
                result["oi"] = (value, now, "rest")
            else:
                raise ValueError("No open interest")
        except Exception as exc:  # noqa: BLE001
            errors["oi"] = f"rest: {type(exc).__name__}: {str(exc)[:100]}"
        current = self._values()
        for key in ("funding", "basis", "oi"):
            if key in result:
                continue
            value, at, source = current[key]
            with self.lock:
                fetched = self._fetched.get(key)
            if source and source.startswith("archive") and fetched and now - fetched < ARCHIVE_REFRESH:
                continue
            if source == "rest" and at is not None and now - at < 3600:
                continue
            try:
                result[key] = self._funding_archive(now) if key == "funding" else self._daily(key, now)
            except Exception as exc:  # noqa: BLE001
                if value is None:
                    errors[key] = f"archive: {type(exc).__name__}: {str(exc)[:120]}"
        with self.lock:
            for key, (value, at, source) in result.items():
                setattr(self, key, value)
                setattr(self, key + "_at", at)
                setattr(self, key + "_source", source)
                self._fetched[key] = now
            self.errors = errors
            self.rest_error = rest_error
            self.updated_at = now
            return all(getattr(self, key) is not None for key in ("funding", "basis", "oi"))

    def status(self, now=None):
        now = time.time() if now is None else float(now)
        out = {}
        with self.lock:
            for key in ("funding", "basis", "oi"):
                value = getattr(self, key)
                at = getattr(self, key + "_at")
                out[key] = {
                    "available": value is not None, "value": value, "at": at,
                    "source": getattr(self, key + "_source"),
                    "lag_days": round((now - at) / 86400.0, 2) if at is not None else None,
                    "error": self.errors.get(key),
                }
            out["rest_error"] = self.rest_error
            out["updated_at"] = self.updated_at
        return out


# ---------------------------------------------------------------------------
# Shadow ledger
# ---------------------------------------------------------------------------

class V20Shadow:
    """SQLite shadow ledger + background collectors. Never enters or notifies."""

    def __init__(self, path, calls_path=None, now=None, poll=1.0):
        path = Path(path)
        self.path = path.with_suffix(".v20.sqlite3")
        self.calls_path = Path(calls_path) if calls_path is not None else path.with_suffix(".binance-contracts.sqlite3")
        self.poll = float(poll)
        self.lock = threading.Lock()
        self.agg = AggFlow()
        self.eth = EthFeed()
        self.funding_feed = MarketContext()
        self.error = None
        self.calls_error = None
        self.started = threading.Event()
        self.running = False
        self._explicit_now = now is not None
        self._started_at = None
        self._now = time.time() if now is None else float(now)
        self._init()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def _init(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.error = f"init: {type(exc).__name__}: {exc}"
            self._started_at = None
            return
        try:
            with self.lock, closing(self.connect()) as db, db:
                try:
                    db.execute("PRAGMA journal_mode=WAL")
                except sqlite3.Error:
                    pass
                db.executescript(SCHEMA)
                existing = {row[1] for row in db.execute("PRAGMA table_info(v20_shadow)")}
                for field in ("book_at", "spot_at"):
                    if field not in existing:
                        db.execute(f"ALTER TABLE v20_shadow ADD COLUMN {field} REAL")
                # Pre-upgrade rows remain available for audit, excluded from coverage.
                db.execute("""UPDATE v20_shadow SET capture_source='legacy_late'
                              WHERE capture_source='live' AND
                              (captured>=start OR captured<start-6 OR book_at IS NULL
                               OR (pred_start IS NOT NULL AND pred_start<>start))""")
                if self._explicit_now:
                    # Tests/embedded callers that pass ``now`` define the clock;
                    # production (no ``now``) persists started_at on first run.
                    db.execute("INSERT OR IGNORE INTO v20_meta VALUES ('started_at', ?)",
                               (repr(float(self._now)),))
                db.execute("INSERT OR IGNORE INTO v20_meta VALUES ('version', ?)", (VERSION,))
                self._reconcile(db, self._now)
        except sqlite3.Error as exc:
            self.error = f"init: {type(exc).__name__}: {exc}"
        self._started_at = self._read_started_at()

    def _read_started_at(self):
        try:
            with closing(self.connect()) as db:
                row = db.execute("SELECT value FROM v20_meta WHERE key='started_at'").fetchone()
            if row:
                value = _num(row[0])
                if value is not None:
                    return value
        except sqlite3.Error:
            pass
        return None if not self._explicit_now else self._now

    def _mark_started(self, now=None):
        """Persist the first real start time; later restarts keep it."""
        at = time.time() if now is None else float(now)
        try:
            with self.lock, closing(self.connect()) as db, db:
                db.execute("INSERT OR IGNORE INTO v20_meta VALUES ('started_at', ?)", (repr(at),))
                row = db.execute("SELECT value FROM v20_meta WHERE key='started_at'").fetchone()
            value = _num(row[0]) if row else at
            self._started_at = value if value is not None else at
        except sqlite3.Error as exc:
            self.error = f"started_at: {type(exc).__name__}: {exc}"
            if self._started_at is None:
                self._started_at = at
        return self._started_at

    # -- ledger sync -------------------------------------------------------

    def _reconcile(self, db, now):
        """Mirror actual entries and their settled outcomes from interval_calls."""
        if not self.calls_path.is_file():
            self.calls_error = "interval_calls ledger not found"
            return 0
        try:
            with closing(sqlite3.connect(f"file:{self.calls_path.resolve()}?mode=ro", uri=True, timeout=1)) as src:
                calls = src.execute(
                    "SELECT start,captured,side,entry,entry_at,settle,settle_at "
                    "FROM interval_calls ORDER BY start"
                ).fetchall()
        except sqlite3.Error as exc:
            self.calls_error = f"{type(exc).__name__}: {exc}"
            return 0
        self.calls_error = None
        changed = 0
        for start, captured, side, entry, entry_at, settle, settle_at in calls:
            start = int(start)
            actual, hit = _hit(entry, settle, side)
            existing = db.execute(
                """SELECT is_entry, side, entry, entry_at, settle, settle_at, actual, hit
                   FROM v20_shadow WHERE start=?""",
                (start,),
            ).fetchone()
            if existing is not None:
                if (existing["is_entry"] == 1 and existing["side"] == side
                        and existing["entry"] == entry and existing["entry_at"] == entry_at
                        and existing["settle"] == settle and existing["settle_at"] == settle_at
                        and existing["actual"] == actual and existing["hit"] == hit):
                    continue
                db.execute(
                    """UPDATE v20_shadow SET is_entry=1, side=?, entry=?, entry_at=?, settle=?,
                       settle_at=?, actual=?, hit=?, updated_at=? WHERE start=?""",
                    (side, entry, entry_at, settle, settle_at, actual, hit, now, start),
                )
                changed += 1
            else:
                db.execute(
                    """INSERT OR IGNORE INTO v20_shadow
                       (start,captured,capture_source,entry,entry_at,settle,settle_at,side,actual,hit,
                        is_entry,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?)""",
                    (start, captured, "interval_backfill", entry, entry_at, settle, settle_at,
                     side, actual, hit, now, now),
                )
                changed += 1
        return changed

    def sync(self, now=None):
        now = time.time() if now is None else float(now)
        try:
            with self.lock:
                with closing(self.connect()) as db, db:
                    changed = self._reconcile(db, now)
            return changed
        except sqlite3.Error as exc:
            self.error = f"sync: {type(exc).__name__}: {exc}"
            return 0

    # -- feature capture ---------------------------------------------------

    def _agg_snapshot(self, now):
        try:
            return self.agg.snapshot(now)
        except Exception:  # noqa: BLE001 - collector must never block the check
            return None

    def _eth_snapshot(self, now):
        try:
            return self.eth.snapshot(now)
        except Exception:  # noqa: BLE001
            return None

    def _context_values(self):
        return self.funding_feed._values()

    def _features(self, state, now, snapshot_error=None):
        f = {name: None for name in FEATURE_COLUMNS}
        state = _dict(state)
        current = _dict(state.get("current"))
        wave = _dict(state.get("wave"))
        depth = _dict(wave.get("depth"))
        direction = _dict(wave.get("direction_inputs"))
        # A prior research prediction can be 30–150 seconds off its target.
        pred = _dict(state.get("target"))
        f.update(book_at=_num(wave.get("book_at")), spot_at=_num(wave.get("at")))
        tick = _dict(state.get("tick"))

        index_price = _num(current.get("current"))
        index_at = _num(current.get("current_at"))
        if index_price is None:
            index_price = _num(tick.get("price"))
            index_at = _num(tick.get("at"))
        spot_price = _num(wave.get("price"))
        f.update(index_price=index_price, index_at=index_at, spot_price=spot_price)
        if spot_price is not None and index_price is not None:
            spread = spot_price - index_price
            f["spot_index_spread"] = spread
            if index_price > 0:
                f["spot_index_spread_bps"] = spread / index_price * 10_000.0

        if pred:
            f["pred_side"] = pred.get("side") if pred.get("side") in ("up", "down") else None
            f["pred_start"] = _num(pred.get("start"))
            f["candidate_up"] = _num(pred.get("candidate_up"))
            f["model_up"] = _num(pred.get("model_up"))
            f["model_version"] = pred.get("version") if isinstance(pred.get("version"), str) else None
        if f["model_version"] is None:
            f["model_version"] = DIRECTION_VERSION

        f["loc"] = _num(wave.get("loc"))
        f["depth_buy"] = _num(depth.get("buy"))
        f["spread"] = _num(depth.get("spread"))
        f["depth_levels"] = DEPTH_LEVELS if f["depth_buy"] is not None else None
        f["cvd"] = _num(wave.get("cvd"))
        f["flow_fast"] = _num(direction.get("fast"))
        f["flow_slow"] = _num(direction.get("slow"))

        eth = self._eth_snapshot(now)
        if eth:
            f.update(eth_price=_num(eth.get("price")), eth_ret_1m=_num(eth.get("ret_1m")),
                     eth_ret_5m=_num(eth.get("ret_5m")), eth_ret_15m=_num(eth.get("ret_15m")),
                     eth_asof=_num(eth.get("asof")))
        agg = self._agg_snapshot(now)
        if agg:
            f.update(agg_net_1m=_num(agg.get("net_1m")), agg_net_5m=_num(agg.get("net_5m")),
                     agg_buy_1m=_num(agg.get("buy_1m")), agg_sell_1m=_num(agg.get("sell_1m")),
                     agg_large_net_1m=_num(agg.get("large_net_1m")),
                     agg_large_net_5m=_num(agg.get("large_net_5m")),
                     agg_large_share_5m=_num(agg.get("large_share_5m")),
                     agg_trades_1m=int(agg["trades_1m"]) if _num(agg.get("trades_1m")) is not None else None,
                     agg_asof=_num(agg.get("asof")))

        context = self._context_values()
        for key, column in (("funding", "funding"), ("basis", "basis"), ("oi", "oi")):
            value, at, source = context.get(key, (None, None, None))
            if _num(at) is None or _num(at) > now:
                continue
            f[column + ("_rate" if key == "funding" else "")] = _num(value)
            f[column + "_at"] = _num(at)
            f[column + "_source"] = source if isinstance(source, str) else None

        agg_status = self.agg.status(now)
        eth_status = self.eth.status(now)
        ctx_status = self.funding_feed.status(now)
        row_coverage = {
            "snapshot_error": snapshot_error,
            "depth": "ok" if f["depth_buy"] is not None else "missing",
            "agg": "ok" if f["agg_net_1m"] is not None else agg_status.get("status"),
            "eth": "ok" if f["eth_ret_1m"] is not None else eth_status.get("status"),
            "funding": "ok" if f["funding_rate"] is not None else ("unavailable" if not ctx_status["funding"]["available"] else "missing"),
            "basis": "ok" if f["basis"] is not None else ("unavailable" if not ctx_status["basis"]["available"] else "missing"),
            "oi": "ok" if f["oi"] is not None else ("unavailable" if not ctx_status["oi"]["available"] else "missing"),
        }
        try:
            f["coverage"] = json.dumps(row_coverage, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            f["coverage"] = None
        return f

    def _capture(self, db, slot, now, feats):
        if not slot-CAPTURE_WINDOW <= now < slot or feats["pred_start"] != slot:
            return False
        if any(feats[key] is None or not slot-CAPTURE_WINDOW <= feats[key] <= now
               for key in ("index_at", "book_at", "spot_at")):
            return False
        if (feats["index_price"] is None or feats["spot_price"] is None
                or not 0 < (feats["depth_buy"] or 0) < 1):
            return False
        columns = ", ".join(FEATURE_COLUMNS)
        marks = ", ".join("?" for _ in FEATURE_COLUMNS)
        values = [feats.get(name) for name in FEATURE_COLUMNS]
        # Only interval_calls can supply the true first-second entry price.
        cur = db.execute(
            f"""INSERT OR IGNORE INTO v20_shadow
                (start,captured,capture_source,is_entry,{columns},created_at,updated_at)
                VALUES (?,?,'live',0,{marks},?,?)""",
            (slot, now, *values, now, now),
        )
        return cur.rowcount == 1

    def tick(self, now, state=None, snapshot_error=None):
        """Freeze one fresh, pre-boundary observation. Never fill a missed slot."""
        now = float(now)
        try:
            slot = (int(now)//ENTRY_INTERVAL + 1)*ENTRY_INTERVAL
            wave = _dict(_dict(state).get("wave"))
            feats = None
            if (not snapshot_error and 0 < slot - now <= CAPTURE_WINDOW and wave.get("fresh")
                    and wave.get("asof") == (slot-1)//60*60):
                feats = self._features(state, now)
            with self.lock, closing(self.connect()) as db, db:
                self._reconcile(db, now)
                if feats is not None:
                    self._capture(db, slot, now, feats)
            self.error = snapshot_error
            return True
        except Exception as exc:  # noqa: BLE001 - isolate shadow collection
            self.error = f"tick: {type(exc).__name__}: {exc}"
            return False

    def pulse(self, now, snapshot):
        """One poll: read the dashboard snapshot defensively, then tick."""
        state, error = None, None
        try:
            if snapshot is not None:
                state = snapshot(now)
        except Exception as exc:  # noqa: BLE001
            error = f"snapshot: {type(exc).__name__}: {str(exc)[:120]}"
        try:
            return self.tick(now, state, error)
        except Exception as exc:  # noqa: BLE001
            self.error = f"pulse: {type(exc).__name__}: {exc}"
            return False

    # -- background collectors --------------------------------------------

    def _run_agg(self, stop):
        try:
            import websocket
        except ImportError:
            self.agg.error = "websocket client unavailable"
            return
        delay = 1
        while not stop.is_set():
            conn = None
            try:
                conn = websocket.create_connection(AGG_STREAM, timeout=10)
                last_activity = time.time()
                self.agg.error = None
                delay = 1
                while not stop.is_set():
                    try:
                        raw = conn.recv()
                    except websocket.WebSocketTimeoutException:
                        # A half-open socket can keep timing out without raising;
                        # reconnect when the stream has been silent past the gate.
                        if time.time() - last_activity > AGG_MAX_AGE:
                            raise TimeoutError("agg stream idle")
                        continue
                    last_activity = time.time()
                    try:
                        self.agg.ingest(raw, time.time())
                    except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
                        self.agg.parse_errors += 1
            except Exception as exc:  # noqa: BLE001 - reconnect on any feed error
                self.agg.error = f"{type(exc).__name__}: {str(exc)[:120]}"
                stop.wait(delay)
                delay = min(30, delay * 2)
            finally:
                if conn is not None:
                    try:
                        conn.close(timeout=0.2)
                    except Exception:  # noqa: BLE001
                        pass

    def _fetch_eth_klines(self):
        raw = _fetch(ETH_KLINES, REST_TIMEOUT)
        rows = json.loads(raw)
        if not isinstance(rows, list):
            raise ValueError("Bad ETH kline response")
        return rows

    def _run_eth(self, stop):
        try:
            import websocket
        except ImportError:
            self.eth.error = "websocket client unavailable"
            return
        delay = 2
        while not stop.is_set():
            conn = None
            try:
                try:
                    self.eth.seed(self._fetch_eth_klines(), time.time())
                    delay = 2
                except Exception as exc:  # noqa: BLE001 - REST is only a seed/fallback
                    self.eth.error = f"rest: {type(exc).__name__}: {str(exc)[:100]}"
                conn = websocket.create_connection(ETH_STREAM, timeout=10)
                last_activity = time.time()
                while not stop.is_set():
                    try:
                        raw = conn.recv()
                    except websocket.WebSocketTimeoutException:
                        if time.time() - last_activity > ETH_MAX_AGE:
                            raise TimeoutError("eth stream idle")
                        continue
                    last_activity = time.time()
                    try:
                        self.eth.ingest(raw, time.time())
                    except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
                        self.eth.parse_errors += 1
            except Exception as exc:  # noqa: BLE001
                self.eth.error = f"{type(exc).__name__}: {str(exc)[:120]}"
                stop.wait(delay)
                delay = min(30, delay * 2)
            finally:
                if conn is not None:
                    try:
                        conn.close(timeout=0.2)
                    except Exception:  # noqa: BLE001
                        pass

    def _run_funding(self, stop):
        while not stop.is_set():
            try:
                ready = self.funding_feed.refresh(time.time())
            except Exception as exc:  # noqa: BLE001
                ready = False
                self.funding_feed.rest_error = f"{type(exc).__name__}: {str(exc)[:120]}"
            stop.wait(REST_REFRESH if ready else REST_RETRY)

    def run(self, stop, snapshot):
        """Background entry point started by dashboard.py.

        ``snapshot`` is a callable ``snapshot(now) -> state`` (the compact
        ``BinanceContracts.state`` dict). Collector threads are children of
        this loop and all errors are isolated from the live market thread.
        """
        self._mark_started()
        self.started.set()
        self.running = True
        workers = []
        for name, target in (("v20-agg", self._run_agg), ("v20-eth", self._run_eth),
                             ("v20-funding", self._run_funding)):
            worker = threading.Thread(target=target, args=(stop,), name=name, daemon=True)
            workers.append(worker)
        for worker in workers:
            worker.start()
        try:
            while not stop.is_set():
                self.pulse(time.time(), snapshot)
                stop.wait(self.poll)
        finally:
            self.running = False
            for worker in workers:
                worker.join(timeout=1.0)

    # -- state -------------------------------------------------------------

    @staticmethod
    def _public(row):
        if row is None:
            return None
        item = dict(row)
        coverage = item.get("coverage")
        if isinstance(coverage, str):
            try:
                item["coverage"] = json.loads(coverage)
            except ValueError:
                pass
        return item

    @staticmethod
    def _expected_checks(started_at, now):
        first = (int(started_at) // ENTRY_INTERVAL + 1) * ENTRY_INTERVAL
        last = int(now) // ENTRY_INTERVAL * ENTRY_INTERVAL
        if last < first:
            return 0
        return (last - first) // ENTRY_INTERVAL + 1

    @staticmethod
    def _item(status, covered, total, **extra):
        out = {"status": status, "covered": int(covered), "total": int(total)}
        out.update({key: value for key, value in extra.items() if value is not None})
        return out

    def _all_checks(self, db, now):
        """10-minute-boundary feature diagnostics, independent of actual entries.

        These rows are a research sample only.  They do not feed the 200-entry
        gate, live entries, alerts or risk state.
        """
        rows = [dict(r) for r in db.execute(
            """SELECT start,pred_side,candidate_up,model_up,depth_buy,agg_net_1m,agg_net_5m,
                      agg_large_net_1m,agg_large_net_5m,eth_ret_1m,eth_ret_5m,
                      spot_index_spread_bps,cvd,flow_fast,flow_slow
               FROM v20_shadow WHERE capture_source='live' AND start%600=0 AND depth_buy IS NOT NULL"""
        )]
        labels = {}
        if rows and self.calls_path.is_file():
            try:
                with closing(sqlite3.connect(f"file:{self.calls_path.resolve()}?mode=ro", uri=True, timeout=1)) as src:
                    marks = ",".join("?" for _ in rows)
                    labels = {
                        int(start): actual
                        for start, actual in src.execute(
                            f"SELECT start,actual FROM rounds WHERE start IN ({marks})",
                            [r["start"] for r in rows],
                        )
                    }
            except sqlite3.Error:
                labels = {}
        resolved = []
        pending = ties = 0
        for r in rows:
            actual = labels.get(int(r["start"]))
            if actual in ("up", "down"):
                resolved.append((r, 1 if actual == "up" else 0))
            elif actual == "tie":
                ties += 1
            else:
                pending += 1
        n = len(resolved)
        c_hits = sum(int(r.get("pred_side") in ("up", "down") and
                         (r["pred_side"] == ("up" if y else "down"))) for r, y in resolved)
        baseline = dict(**vars(accuracy(n, c_hits)))
        # Baseline uses the existing research prediction side; Brier uses the two
        # frozen probabilities when present.
        briers = {"candidate_up": [], "model_up": []}
        for r, y in resolved:
            for name in briers:
                p = _num(r.get(name))
                if p is not None and 0 <= p <= 1:
                    briers[name].append((p - y) ** 2)
        feature_names = (
            "depth_buy", "agg_net_1m", "agg_net_5m", "agg_large_net_1m", "agg_large_net_5m",
            "eth_ret_1m", "eth_ret_5m", "spot_index_spread_bps",
            "cvd", "flow_fast", "flow_slow",
        )
        features = {}
        for name in feature_names:
            vals = []
            for r, y in resolved:
                v = _num(r.get(name))
                if v is None or v == 0:
                    continue
                side = "up" if (v > 0.5 if name == "depth_buy" else v > 0) else "down"
                vals.append(int(side == ("up" if y else "down")))
            features[name] = dict(**vars(accuracy(len(vals), sum(vals))))
        # ``agg_large_share_5m`` is a magnitude (0..1), not a direction, so it is
        # intentionally not given a signed single-feature hit rate.
        return {
            "grid_seconds": 600,
            "samples": n, "pending": pending, "ties": ties,
            "baseline": {**baseline,
                         "brier_candidate_up": (sum(briers["candidate_up"]) / len(briers["candidate_up"])
                                                if briers["candidate_up"] else None),
                         "brier_model_up": (sum(briers["model_up"]) / len(briers["model_up"])
                                            if briers["model_up"] else None)},
            "features": features,
            "note": "10分钟整点全检查点诊断；不是实际入场，不计入200门，也不影响live。",
        }

    def state(self, now=None):
        now = time.time() if now is None else float(now)
        try:
            with closing(self.connect()) as db:
                meta = {row["key"]: row["value"] for row in db.execute("SELECT key,value FROM v20_meta")}
                started_at = _num(meta.get("started_at"))
                # The 200-sample gate only counts actual entries at checks that
                # happened strictly after V20Shadow first started. Older ledger
                # rows remain visible as a baseline but never enter the gate.
                gate_at = started_at if started_at is not None else now
                first_expected = (int(gate_at) // ENTRY_INTERVAL + 1) * ENTRY_INTERVAL
                scored = db.execute(
                    """SELECT count(*) AS n, coalesce(sum(hit),0) AS h FROM v20_shadow
                       WHERE is_entry=1 AND actual IN ('up','down') AND hit IS NOT NULL AND start>=?""",
                    (first_expected,),
                ).fetchone()
                legacy_scored = db.execute(
                    """SELECT count(*) AS n, coalesce(sum(hit),0) AS h FROM v20_shadow
                       WHERE is_entry=1 AND actual IN ('up','down') AND hit IS NOT NULL AND start<?""",
                    (first_expected,),
                ).fetchone()
                entries = db.execute(
                    """SELECT count(*) AS total, coalesce(sum(actual='tie'),0) AS ties,
                       coalesce(sum(actual IS NULL),0) AS pending FROM v20_shadow
                       WHERE is_entry=1 AND start>=?""",
                    (first_expected,),
                ).fetchone()
                legacy_entries = db.execute(
                    """SELECT count(*) AS total, coalesce(sum(actual='tie'),0) AS ties,
                       coalesce(sum(actual IS NULL),0) AS pending FROM v20_shadow
                       WHERE is_entry=1 AND start<?""",
                    (first_expected,),
                ).fetchone()
                rows_total = db.execute("SELECT count(*) FROM v20_shadow").fetchone()[0]
                live_total_all = db.execute(
                    "SELECT count(*) FROM v20_shadow WHERE capture_source='live'"
                ).fetchone()[0]
                backfill_total = db.execute(
                    "SELECT count(*) FROM v20_shadow WHERE capture_source='interval_backfill'"
                ).fetchone()[0]
                live_since = db.execute(
                    "SELECT count(*) FROM v20_shadow WHERE capture_source='live' AND start>=?",
                    (first_expected,),
                ).fetchone()[0]
                counts = db.execute(
                    """SELECT count(*) AS total,
                       coalesce(sum(depth_buy IS NOT NULL),0) AS depth,
                       coalesce(sum(agg_net_1m IS NOT NULL),0) AS agg,
                       coalesce(sum(eth_ret_1m IS NOT NULL),0) AS eth,
                       coalesce(sum(funding_rate IS NOT NULL),0) AS funding,
                       coalesce(sum(basis IS NOT NULL),0) AS basis,
                       coalesce(sum(oi IS NOT NULL),0) AS oi
                       FROM v20_shadow WHERE capture_source='live'"""
                ).fetchone()
                latest = db.execute("SELECT * FROM v20_shadow WHERE capture_source='live' ORDER BY start DESC LIMIT 1").fetchone()
                last_entry = db.execute(
                    "SELECT * FROM v20_shadow WHERE is_entry=1 ORDER BY start DESC LIMIT 1"
                ).fetchone()
                all_checks = self._all_checks(db, now)
        except Exception as exc:  # noqa: BLE001 - state must stay JSON-safe
            return {
                "version": VERSION, "required": REQUIRED_SAMPLES, "samples": 0, "hits": 0,
                "accuracy": None, "lower": None, "ready": False, "shadow_only": True,
                "release": False, "status": "shadow", "started_at": None, "latest": None,
                "coverage": {}, "error": f"state: {type(exc).__name__}: {exc}",
            }

        started = self.started.is_set() and started_at is not None
        # Before the collector thread starts, the gate reports starting/0/200
        # even if a manual sync happened to mirror future ledger rows.
        samples = int(scored["n"]) if started else 0
        hits = int(scored["h"]) if started else 0
        stats = accuracy(samples, hits)
        legacy_stats = accuracy(int(legacy_scored["n"]), int(legacy_scored["h"]))
        sample_gate = samples >= REQUIRED_SAMPLES
        accuracy_gate = stats.lower is not None and stats.lower >= MIN_LOWER
        ready = started and sample_gate and accuracy_gate

        total_live = int(counts["total"])
        expected = self._expected_checks(started_at, now) if started_at is not None else 0
        agg_status = self.agg.status(now)
        eth_status = self.eth.status(now)
        ctx_status = self.funding_feed.status(now)

        def collected(covered, collector=None):
            if total_live == 0:
                if collector is None:
                    return "pending"
                return "pending" if collector.get("status") == "ok" else "unavailable"
            if covered == total_live:
                return "ok"
            if covered > 0:
                return "partial"
            if collector is None:
                return "missing"
            return "missing" if collector.get("status") == "ok" else "unavailable"

        coverage = {
            "rows": {"total": int(rows_total), "live": int(live_total_all),
                     "backfilled": int(backfill_total)},
            "checks": {"expected": expected, "recorded": int(live_since),
                       "missing": max(0, expected - int(live_since))},
            "depth": self._item(collected(int(counts["depth"])), int(counts["depth"]), total_live),
            "agg": self._item(collected(int(counts["agg"]), agg_status), int(counts["agg"]), total_live,
                              source="binance:aggTrade", last_at=agg_status.get("last_at"),
                              error=agg_status.get("error")),
            "eth": self._item(collected(int(counts["eth"]), eth_status), int(counts["eth"]), total_live,
                              source="binance:ethusdt@kline_1m", last_at=eth_status.get("last_at"),
                              error=eth_status.get("error")),
        }
        for key in ("funding", "basis", "oi"):
            info = ctx_status[key]
            covered = int(counts[key])
            if total_live == 0:
                state_name = "pending" if info["available"] else "unavailable"
            elif covered == total_live:
                state_name = "ok"
            elif covered > 0:
                state_name = "partial"
            else:
                state_name = "missing" if info["available"] else "unavailable"
            coverage[key] = self._item(
                state_name, covered, total_live, source=info["source"],
                lag_days=info["lag_days"], last_at=info["at"], error=info["error"],
            )

        return {
            "version": VERSION,
            "started_at": started_at,
            "started": started,
            "running": self.running,
            "first_slot": first_expected if started_at is not None else None,
            "required": REQUIRED_SAMPLES,
            "samples": samples,
            "hits": hits,
            "accuracy": stats.accuracy,
            "lower": stats.lower,
            "target_lower": MIN_LOWER,
            "sample_gate": sample_gate,
            "accuracy_gate": accuracy_gate,
            "ready": ready,
            "shadow_only": True,
            "release": False,
            "status": "shadow" if started else "starting",
            "legacy": {"samples": int(legacy_scored["n"]), "hits": int(legacy_scored["h"]),
                       "accuracy": legacy_stats.accuracy, "lower": legacy_stats.lower,
                       "entries": int(legacy_entries["total"]),
                       "ties": int(legacy_entries["ties"]),
                       "pending": int(legacy_entries["pending"])},
            "entries": {"total": int(entries["total"]), "ties": int(entries["ties"]),
                        "pending": int(entries["pending"])},
            "all_checks": all_checks,
            "latest": self._public(latest),
            "last_entry": self._public(last_entry),
            "coverage": coverage,
            "collectors": {
                "agg": agg_status, "eth": eth_status,
                "funding": {key: ctx_status[key] for key in ("funding", "basis", "oi")},
                "funding_rest_error": ctx_status.get("rest_error"),
                "snapshot_error": self.error, "calls_error": self.calls_error,
            },
            "note": ("未达 200 个已判定、非平局入场样本前不放行；V20 仅影子记录，"
                     "不改变 live 入场、提醒、模型或账本。200 样本只统计 V20Shadow "
                     "启动之后新记录并到期的实际入场；旧账本仅作基线展示。"),
            "error": self.error,
            "updated_at": now,
        }


def main(argv=None):
    import argparse
    from .storage import DEFAULT_INDEX_DB

    parser = argparse.ArgumentParser(description="V20 shadow ledger state")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    obj = V20Shadow(DEFAULT_INDEX_DB)
    state = obj.state()
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print(
            f"V20 shadow {state['samples']}/{state['required']} "
            f"hits={state['hits']} ready={state['ready']} shadow_only={state['shadow_only']}"
        )


if __name__ == "__main__":
    main()
