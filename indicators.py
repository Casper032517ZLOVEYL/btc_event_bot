import time
from collections import deque
from statistics import fmean, pstdev
from threading import Lock

from .market import FeedError, number, okx_rows

CHART_PERIODS = (1, 5, 15)
HISTORY_BARS = 300
BOLL_PERIOD = 20


def ema(values, period):
    """Seed with the first full simple average, then update on each value."""
    result = [None] * len(values)
    if len(values) < period:
        return result
    average = fmean(values[:period])
    result[period - 1] = average
    alpha = 2 / (period + 1)
    for index in range(period, len(values)):
        average += alpha * (values[index] - average)
        result[index] = average
    return result


def add_indicators(run):
    closes = [bar["close"] for bar in run]
    fast = ema(closes, 12)
    slow = ema(closes, 26)
    dif = [fast[index] - slow[index] for index in range(25, len(closes))]
    dea = ema(dif, 9)
    recent = deque(maxlen=BOLL_PERIOD)

    for index, bar in enumerate(run):
        if fast[index] is not None:
            bar["ema_fast"] = fast[index]
        if slow[index] is not None:
            bar["ema_slow"] = slow[index]
        recent.append(bar["close"])
        if len(recent) == BOLL_PERIOD:
            middle = fmean(recent)
            band = 2 * pstdev(recent, mu=middle)
            bar["boll"] = {"upper": middle + band, "middle": middle, "lower": middle - band}
        if index >= 25:
            line, average = dif[index - 25], dea[index - 25]
            bar["dif"] = line
            if average is not None:
                bar["dea"] = average
                bar["histogram"] = line - average


def chart_bars(raw, minutes, now):
    interval = minutes * 60
    current = int(now) // interval * interval
    bars = {}
    for row in raw:
        start = int(row[0]) // 1000
        confirmed = row[5] == "1"
        if start % interval or start > current:
            continue
        if confirmed and start + interval > now:
            continue
        if not confirmed and (row[5] != "0" or start != current):
            continue
        opening, high, low, close = (number(value, 0.01, 100_000_000) for value in row[1:5])
        if not low <= min(opening, close) <= max(opening, close) <= high:
            continue
        bars[start] = {"start": start, "open": opening, "high": high, "low": low,
                       "close": close, "confirmed": confirmed}

    ordered = [bars[start] for start in sorted(bars)]
    run = []
    for bar in ordered:
        if run and bar["start"] - run[-1]["start"] != interval:
            add_indicators(run)
            run = []
        run.append(bar)
    add_indicators(run)
    return ordered


class ChartFeed:
    """Share recent OKX responses between browsers and retain them on a failed poll."""

    def __init__(self):
        self.cache = {}
        self.next_poll = {}
        self.lock = Lock()

    def read(self, minutes):
        started = time.monotonic()
        with self.lock:
            if started < self.next_poll.get(minutes, 0):
                return self.cache.get(minutes, {"bars": [], "error": None})
            self.next_poll[minutes] = started + 12

        try:
            raw = okx_rows("index-candles", bar=f"{minutes}m", limit=HISTORY_BARS)
            bars = chart_bars(raw, minutes, time.time())
            if not bars:
                raise FeedError("OKX 暂无可用 K 线")
            payload = {"bars": bars, "error": None}
        except (FeedError, KeyError, TypeError, ValueError, IndexError) as exc:
            with self.lock:
                cached = self.cache.get(minutes, {"bars": []})
            payload = {"bars": cached["bars"], "error": str(exc)}

        with self.lock:
            self.cache[minutes] = payload
            self.next_poll[minutes] = time.monotonic() + 5
        return payload
