"""Public spot diagnostics. Only completed bars enter the prospective wave rule."""

from collections import deque
from datetime import datetime
import json
import threading
import time
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from .binance_direction import spot_features

INTERVALS = (1, 3, 5, 15)
STREAM = "wss://data-stream.binance.vision/stream?streams=" "btcusdt@kline_1m/btcusdt@depth20@1000ms"
HISTORY = "https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=1m&limit=1000"
NY = ZoneInfo("America/New_York")
MAX_AGE = 6
# "30-minute high/low" is operationalised as the extreme 10% tail. Exact
# tick highs/lows are too rare for a usable entry cadence.
LOW_ZONE = 0.10
HIGH_ZONE = 0.90


def candle(t, o, h, l, c, volume, quote, active):
    t = int(t)
    o, h, l, c, volume, quote, active = map(float, (o, h, l, c, volume, quote, active))
    if (
        t % 60000
        or not 0 < l <= min(o, c) <= max(o, c) <= h < 1e9
        or not 0 <= active <= quote < 1e16
        or not 0 <= volume < 1e12
    ):
        raise ValueError("Invalid candle")
    return t // 1000, o, h, l, c, volume, quote, active


def book(data):
    sides = []
    for key, sign in (("bids", -1), ("asks", 1)):
        rows = [(float(x), float(y)) for x, y in data[key]]
        if (
            len(rows) != 20
            or not all(0 < x < 1e9 and 0 < y < 1e12 for x, y in rows)
            or any(sign * (b[0] - a[0]) <= 0 for a, b in zip(rows, rows[1:]))
        ):
            raise ValueError("Invalid depth")
        sides.append(rows)
    bids, asks = sides
    spread = asks[0][0] - bids[0][0]
    if spread <= 0:
        raise ValueError("Crossed depth")
    buy, sell = (sum(y for x, y in rows) for rows in sides)
    return dict(bids=bids[:4], asks=asks[:4], buy=buy / (buy + sell), spread=spread)


def ema(xs, n):
    out = [xs[0]]
    for x in xs[1:]:
        out.append(out[-1] + 2 * (x - out[-1]) / (n + 1))
    return out


def rsi(xs, n):
    dx = [b - a for a, b in zip(xs, xs[1:])]
    gain = sum(max(x, 0) for x in dx[:n]) / n
    loss = sum(max(-x, 0) for x in dx[:n]) / n
    for x in dx[n:]:
        gain += (max(x, 0) - gain) / n
        loss += (max(-x, 0) - loss) / n
    return 100 * gain / (gain + loss) if gain + loss else 50.0


def chart(rows, minutes):
    if minutes not in INTERVALS:
        raise ValueError("Unsupported interval")
    span = minutes * 60
    bars = []
    for row in rows:
        t, o, h, l, c, v = row[:6]
        start = t // span * span
        if not bars or start != bars[-1][0]:
            if t == start:
                bars.append([start, o, h, l, c, v])
        else:
            b = bars[-1]
            b[2:] = max(b[2], h), min(b[3], l), c, b[5] + v
    if not bars:
        return []
    closes = [b[4] for b in bars]
    fast, slow = ema(closes, 7), ema(closes, 25)
    mid = [(b[2] + b[3]) / 2 for b in bars]
    for i, b in enumerate(bars):
        osc = sum(mid[i - 4 : i + 1]) / 5 - sum(mid[i - 34 : i + 1]) / 35 if i >= 34 else None
        b.extend((fast[i], slow[i], osc))
    return bars[-180:]


def pivots(rows):
    """ATR-sized reversals on closes. Only emit a turn on a subsequent confirmation."""
    result = []
    hi = lo = None
    direction = 0
    ranges = deque(maxlen=14)
    for prev, b in zip(rows, rows[1:]):
        ranges.append(max(b[2], prev[4]) - min(b[3], prev[4]))
        if len(ranges) < 14:
            continue
        point = (b[0], b[4])
        if not hi or b[4] > hi[1]:
            hi = point
        if not lo or b[4] < lo[1]:
            lo = point
        step = max(sum(ranges) / 14 * 1.5, b[4] * 0.0004)
        if direction >= 0 and hi[1] - b[4] >= step:
            result.append(hi)
            direction = -1
            lo = point
        elif direction <= 0 and b[4] - lo[1] >= step:
            result.append(lo)
            direction = 1
            hi = point
    return result


def structure(points, price):
    """Identify candidate impulses and corrections. Never force a count."""
    result = dict(
        stage="—", trend=0, invalid=None, checks=[], failure=False, targets=[], points=points[-8:]
    )
    if len(points) < 3:
        return result
    for length in (8, 7, 6, 5, 4, 3):
        if len(points) < length:
            continue
        seq = points[-length:]
        d = 1 if seq[1][1] > seq[0][1] else -1
        x = [d * v for t, v in seq] + [d * price]
        if not x[0] < x[2] < x[1] or x[3] <= x[1]:
            continue
        first = x[1] - x[0]
        third = x[3] - x[2]
        checks = [(x[1] - x[2]) / first, third / first]
        if length >= 4 and x[4] <= x[1]:
            if length == 4:
                return dict(result, stage="4", trend=d, checks=checks, invalid=d * x[1], failure=True)
            continue
        if length >= 5 and x[5] > x[3] and third < min(first, x[5] - x[4]):
            if length == 5:
                return dict(result, stage="5", trend=d, checks=checks, invalid=d * x[4], failure=True)
            continue
        if length >= 6 and x[5] <= x[3]:
            continue
        if length >= 6 and x[6] >= x[5]:
            continue
        if length >= 7 and x[7] >= x[5]:
            continue
        if length == 8 and x[8] >= x[7]:
            continue
        stage = str(length) if length <= 5 else "ABC"[length - 6]
        invalid = x[2] if length == 3 else x[1] if length <= 5 else x[5]
        targets = sorted(d * (x[4] + first * f) for f in (0.618, 1.0)) if length == 4 else []
        return dict(
            result, stage=stage, trend=d, invalid=d * invalid, checks=checks, targets=targets, points=seq
        )
    # A possible second wave is still unconfirmed until the prior extreme breaks.
    a, b = points[-2:]
    if min(a[1], b[1]) < price < max(a[1], b[1]):
        return dict(result, stage="2", trend=1 if b[1] > a[1] else -1, invalid=a[1], points=[a, b])
    return result


def sign(x):
    return (x > 0) - (x < 0)


def indicators(rows):
    if len(rows) < 80 or any(y[0] - x[0] != 60 for x, y in zip(rows, rows[1:])):
        raise ValueError("Missing completed minutes")
    xs = [r[4] for r in rows]
    diff = [a - b for a, b in zip(ema(xs, 12), ema(xs, 26))]
    from .binance_reversal import features
    history = [a - b for a, b in zip(diff, ema(diff, 9))]
    hist = history[-1]
    short, long = rsi(xs, 6), rsi(xs, 14)
    tr = [max(a[4], b[2]) - min(a[4], b[3]) for a, b in zip(rows, rows[1:])]
    atr = sum(tr[-14:]) / 14
    baseline = sum(tr[-74:-14]) / 60
    osc = chart(rows[-80:], 1)[-1][8]
    cvd = sum(2 * r[7] - r[6] for r in rows[-10:])
    points = pivots(rows)
    wave = structure(points, xs[-1])
    fib = None
    if len(points) >= 3:
        a, b, c = [v for t, v in points[-3:]]
        if a != b:
            fib = abs((c - b) / (b - a))
    recent = rows[-30:]
    low30 = min(r[3] for r in recent)
    high30 = max(r[2] for r in recent)
    loc = (xs[-1] - low30) / (high30 - low30) if high30 > low30 else 0.5
    return dict(
        wave=wave,
        direction_inputs=spot_features(rows),
        reversal=features(rows, xs, history, atr),
        ema=ema(xs, 7)[-1] - ema(xs, 25)[-1],
        ewo=osc,
        rsi6=short,
        rsi14=long,
        macd=hist,
        cvd=cvd,
        atr=atr,
        expansion=atr / baseline if baseline else None,
        fib=fib,
        loc=loc,
        bar=xs[-1] - rows[-1][1],
        bar_position=(xs[-1] - rows[-1][3]) / (rows[-1][2] - rows[-1][3])
        if rows[-1][2] > rows[-1][3] else None,
        asof=rows[-1][0] + 60,
    )


def us_open(now):
    local = datetime.fromtimestamp(now, NY)
    return local.weekday() < 5 and 560 <= local.hour * 60 + local.minute < 590


def caution(now, macro):
    if us_open(now):
        return "us_open"
    if any(
        e.get("eligible") and 0 <= now - e["published_at"] <= 1800 and e["first_seen_at"] <= now
        for e in macro.get("events", [])
    ):
        return "news"
    feeds = macro.get("sources", [])
    if not feeds or any(
        x.get("error") or not 0 <= now - (x.get("checked_at") or 0) < 180 for x in feeds
    ):
        return "news_unknown"
    return None


def decide(f, depth, now, macro, streak):
    w = f["wave"]
    # Study the developing correction, not a forecast of the next impulse.
    d = -w["trend"] if w["stage"] in ("2", "4", "A", "C") else 0
    loc = f.get("loc")
    at_low = loc is not None and loc <= LOW_ZONE
    at_high = loc is not None and loc >= HIGH_ZONE
    wave_at_extreme = (d > 0 and at_low) or (d < 0 and at_high)
    votes = [
        d,
        sign(f["ema"]),
        sign(f["ewo"]),
        sign(f["rsi6"] - f["rsi14"]),
        sign(f["macd"]),
        sign(f["cvd"]),
        sign(depth["buy"] - 0.5),
        sign(f["bar"]),
    ]
    count = max(votes.count(1), votes.count(-1))
    reason = caution(now, macro)
    if not reason:
        if streak >= 3:
            reason = "cooldown"
        elif w["failure"]:
            reason = "invalid"
        elif not d:
            reason = "structure"
        elif not wave_at_extreme:
            reason = "location"
        elif not f["expansion"] or not 0.6 <= f["expansion"] <= 2:
            reason = "volatility"
        elif votes[3] != d or votes.count(d) < 6:
            reason = "mixed"
    raw_bias = sign(sum(votes))
    bias = raw_bias if ((raw_bias > 0 and at_low) or (raw_bias < 0 and at_high)) else 0
    return dict(
        bias=bias,
        raw_bias=raw_bias,
        votes=votes,
        count=count,
        reason=reason,
        side=None if reason else ("up" if d > 0 else "down"),
    )


class Spot:
    def __init__(self):
        self.lock = threading.Lock()
        self.rows = []
        self.depth = None
        self.at = self.book_at = 0
        self.features = None
        self.update_id = 0
        self.book_history = deque(maxlen=12)

    def update(self, packet, now):
        stream, body = packet["stream"], packet["data"]
        if stream == "btcusdt@depth20@1000ms":
            levels = book(body)
            with self.lock:
                if body["lastUpdateId"] > self.update_id:
                    self.depth, self.book_at, self.update_id = levels, now, body["lastUpdateId"]
                    self.book_history.append((now, self.update_id, levels["buy"]))
            return
        if stream != "btcusdt@kline_1m" or body["s"] != "BTCUSDT":
            raise ValueError("Unexpected stream")
        k = body["k"]
        at = body["E"] / 1000
        if not -1 <= now - at < MAX_AGE:
            raise ValueError("Delayed data")
        row = candle(*(k[key] for key in ("t", "o", "h", "l", "c", "v", "q", "Q")))
        if not row[0] <= at < row[0] + 65:
            raise ValueError("Delayed candle")
        with self.lock:
            if at <= self.at:
                return
            if not self.rows or row[0] - self.rows[-1][0] not in (0, 60):
                raise ValueError("Minute gap")
            if row[0] == self.rows[-1][0]:
                self.rows[-1] = row
            else:
                self.rows = (self.rows + [row])[-1000:]
            done = self.rows if k["x"] else self.rows[:-1]
            if not self.features or self.features["asof"] != done[-1][0] + 60:
                self.features = indicators(done[-240:])
            self.at = at

    def snapshot(self, now, macro, streak, minutes=1, limit=180):
        with self.lock:
            f, depth, at, book_at, rows = self.features, self.depth, self.at, self.book_at, self.rows[:]
            history = tuple(self.book_history) if not limit else ()
        fresh = bool(
            f
            and depth
            and -1 <= now - at < MAX_AGE
            and -1 <= now - book_at < MAX_AGE
            and 0 <= now - f["asof"] < 66
        )
        if not fresh:
            return dict(fresh=False, at=at, book_at=book_at, reason="stale", bars=[])
        return dict(
            **f,
            **decide(f, depth, now, macro, streak),
            depth=depth,
            at=at,
            book_at=book_at,
            book_history=history,
            price=rows[-1][4],
            minutes=minutes,
            bars=chart(rows, minutes)[-limit:] if limit else [],
            fresh=True
        )

    def run(self, stop, on_update=None):
        import websocket

        delay = 1
        while not stop.is_set():
            conn = None
            try:
                with urlopen(HISTORY, timeout=9) as response:
                    data = json.load(response)
                rows = [candle(*x[:6], x[7], x[10]) for x in data]
                if len(rows) < 100 or any(b[0] - a[0] != 60 for a, b in zip(rows, rows[1:])):
                    raise ValueError("Bad history")
                with self.lock:
                    self.rows = rows
                    self.update_id = 0
                    self.book_history.clear()
                    self.features = self.depth = None
                    self.at = self.book_at = 0
                conn = websocket.create_connection(STREAM, timeout=6)
                delay = 1
                while not stop.is_set():
                    self.update(json.loads(conn.recv()), time.time())
                    if on_update:
                        on_update(time.time())
            except (
                websocket.WebSocketException,
                ValueError,
                KeyError,
                IndexError,
                TypeError,
                OSError,
                ArithmeticError,
            ) as exc:
                with self.lock:
                    self.depth = None
                print("Binance spot reconnect", type(exc).__name__, flush=True)
                stop.wait(delay)
                delay = min(30, delay * 2)
            finally:
                if conn:
                    conn.close(timeout=0.2)
