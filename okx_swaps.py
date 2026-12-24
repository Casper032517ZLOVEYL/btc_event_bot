"""Read-only OKX perpetual watchlist. Public market data, no trading credentials."""
import json
from collections import deque
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from math import ceil

from .live_index import WS_URL
from .market import FeedError, number, okx_rows, request_json

COINS = "BTC ETH SOL XRP BNB DOGE ADA LINK AVAX SUI LTC TRX".split()
STOCKS = "SNDK INTC GOOGL SOXL MU ORCL NVDA AMD TSLA AAPL".split()
SYMBOLS = {s + "-USDT-SWAP": s for s in COINS + STOCKS}
PERIOD = 300
MAX_AGE = 5
ERRORS = (KeyError, TypeError, IndexError, ValueError, OSError, FeedError, AttributeError, ArithmeticError)


def instruments(rows):
    return {r["instId"]: number(r["tickSz"], 1e-10, 100)
            for r in rows if r.get("instId") in SYMBOLS and r.get("state") == "live"
            and r.get("settleCcy") == "USDT" and r.get("instType") == "SWAP"
            and r.get("ctType") == "linear"}


def parse_quote(r):
    if r["instId"] not in SYMBOLS or r["instType"] != "SWAP":
        raise ValueError("instrument")
    bid, ask, last, opening = [number(r[k], 1e-10, 1e9) for k in ("bidPx", "askPx", "last", "open24h")]
    if bid >= ask or any(number(r[k], 0, 1e20) == 0 for k in ("bidSz", "askSz")):
        raise ValueError("book")
    return dict(bid_size=float(r["bidSz"]), ask_size=float(r["askSz"]), bid=bid, ask=ask, last=last, change=last / opening - 1,
                at=number(r["ts"], 1e12, 1e13) / 1000)


def closed_bars(rows, end):
    bars = {}
    for row in rows:
        if row[8] != "1":
            continue
        t = int(row[0])
        if t % (PERIOD * 1000) or t >= end * 1000:
            continue
        o, h, low, c = (number(x, 1e-10, 1e9) for x in row[1:5])
        if not low <= min(o, c) <= max(o, c) <= h or t in bars:
            raise ValueError("invalid candle")
        bars[t] = (t // 1000, o, h, low, c)
    return [bars[t * 1000] for t in range(end - 150 * PERIOD, end, PERIOD)]


def ema(values, n):
    avg = values[0]
    for x in values[1:]:
        avg += 2 * (x - avg) / (n + 1)
    return avg


def trend(values):
    fast, slow = ema(values, 9), ema(values, 21)
    return (1 if fast > slow else -1 if fast < slow else 0), fast, slow


def setup(bars, tick):
    """Only completed bars. The same function is used by historical replay."""
    closes = [b[4] for b in bars]
    # Each 15m close must coincide with an actual UTC quarter-hour.
    slow = [b[4] for b in bars if (b[0] + PERIOD) % 900 == 0]
    short, fast, base = trend(closes)
    long, _, _ = trend(slow)
    atr = sum(max(b[2], a[4]) - min(b[3], a[4]) for a, b in zip(bars[-15:-1], bars[-14:])) / 14
    start = bars[-1][0] + PERIOD
    plan = dict(until=start + PERIOD, short=short, long=long, atr=atr,
                series=closes[-48:], status="mixed")
    if short != long or not short:
        return plan
    if atr < tick * 6 or abs(fast - base) < atr * 0.15:
        return dict(plan, status="flat")
    # Risk is measured from the least favorable edge of the entry band.
    # Budget 12 bps round trip (illustrative, excludes funding).
    sign = short
    center = round(fast / tick)
    half = max(1, round(0.20 * atr / tick))
    worst = center + sign * half
    risk = ceil(1.35 * atr / tick)
    cost = ceil(worst * 0.0012)
    if cost >= risk:
        return dict(plan, status="cost")
    stop = worst - sign * risk
    target = worst + sign * (ceil(1.5 * (risk + cost)) + cost)
    far = target + sign * ceil(0.6 * risk)
    pad = ceil(0.18 * risk)
    if min(stop, far, center - half) <= 0:
        return dict(plan, status="flat")

    def band(a, b):
        return [float(Decimal(str(tick)) * i) for i in sorted((a, b))]

    return dict(plan, status="watch", side=sign, entry=band(center - half, center + half),
                stop=band(stop, stop + sign * pad), take=band(target, far),
                ratio=(abs(target - worst) - cost) / (risk + cost))


def breached(plan, q):
    if plan["side"] == 1:
        return q["bid"] <= plan["stop"][1] or q["bid"] >= plan["take"][0]
    return q["ask"] >= plan["stop"][0] or q["ask"] <= plan["take"][1]


def evaluate(plan, q, now):
    if not q or not -1 <= now - q["at"] < MAX_AGE:
        return dict(status="stale")
    result = dict(q, expires_at=q["at"] + MAX_AGE)
    if not plan or not plan["until"] - PERIOD <= q["at"] <= now + 1 or now >= plan["until"]:
        return dict(result, status="sync")
    result.update(plan)
    if "side" not in plan:
        return result
    px = q["ask"] if plan["side"] == 1 else q["bid"]
    spread = q["ask"] - q["bid"]
    if breached(plan, q) or plan.get("invalid") or spread > min(px * 0.0006, plan["atr"] * 0.15):
        for key in ("side", "entry", "stop", "take", "ratio"):
            result.pop(key)
        result["status"] = "wide" if not (plan.get("invalid") or breached(plan, q)) else "invalid"
    elif plan["entry"][0] <= px <= plan["entry"][1]:
        result["status"] = "ready"
    return result


class SwapMonitor:
    def __init__(self, *, v3=False, signal_factory=None, market_context=False):
        if market_context and not v3:
            raise ValueError("Market context requires a V3 signal")
        self.market_context = market_context
        self.closed_history = {}
        self.signal_factory = signal_factory
        self.v3 = v3
        self.flow = {}
        self.rates = {}
        self.warm = {}
        self.lock = threading.Lock()
        self.ticks = {}
        self.specs = {}
        self.marks = {}
        self.funding = {}
        self.checked = 0
        self.quotes = {}
        self.plans = {}

    def state(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            result = []
            for inst, symbol in SYMBOLS.items():
                item = dict(symbol=symbol, group="crypto" if symbol in COINS else "stock", inst=inst)
                if now - self.checked >= 600:
                    item.update(status="sync")
                elif inst not in self.ticks:
                    item.update(status="offline")
                else:
                    item.update(tick=self.ticks[inst], **self.specs.get(inst, {}))
                    at, mark = self.marks.get(inst, (0, None))
                    if -1 <= now - at < 6:
                        item["mark"] = mark
                    at, funding = self.funding.get(inst, (0, None))
                    if -1 <= now - at < 300:
                        item["funding_at"] = funding
                    if self.v3:
                        self._enrich(item, inst, now)
                    item.update(evaluate(self.plans.get(inst), self.quotes.get(inst), now))
                if item.get("v3") and hasattr(self, "decision"):
                    item["v3"] = self.decision(inst, item["v3"], now)
                result.append(item)
            return result

    def _enrich(self, item, inst, now):
        if "funding_at" in item:
            item["funding_rate"] = self.rates.get(inst)
        q = self.flow.get(inst)
        if q:
            while q and now-q[0][0] > 30:
                q.popleft()
        if q and -1 <= now-q[-1][0] < MAX_AGE:
            total = sum(abs(v) for _,v in q)
            if total:
                item["flow"] = sum(v for _,v in q) / total
        item["warm"] = (inst in self.warm and now-self.warm[inst] >= 30
                        and self.quotes.get(inst, {}).get("at", 0) > self.warm[inst])

    def trade(self, row, now):
        inst = row["instId"]
        at = number(row["ts"],1e12,1e13)/1000
        if inst not in SYMBOLS or row["side"] not in ("buy","sell") or not -1 <= now-at < 30:
            return
        size = number(row["sz"],1e-12,1e20)
        with self.lock:
            flow = self.flow.setdefault(inst,deque(maxlen=50000))
            if not flow or at >= flow[-1][0]:
                flow.append((at, size if row["side"]=="buy" else -size))

    def observe(self, row, now):
        inst = row["instId"]
        q = parse_quote(row)
        with self.lock:
            if not -1 <= now - q["at"] < MAX_AGE or q["at"] < self.quotes.get(inst, {}).get("at", 0):
                return
            if self.v3 and q["at"]-self.quotes.get(inst,{}).get("at",0) >= MAX_AGE:
                self.warm[inst] = q["at"]
            self.quotes[inst] = q
            plan = self.plans.get(inst)
            if plan and "side" in plan and plan["until"] - PERIOD <= q["at"] < plan["until"] and breached(plan, q):
                plan["invalid"] = True

    def _load(self, inst, end, tick):
        rows = okx_rows("candles", instId=inst, bar="5m", limit=155)
        bars = closed_bars(rows, end)
        plan = setup(bars, tick)
        if self.v3:
            from .v3_policy import signal
            volumes = {int(r[0])//1000:number(r[5],0,1e20) for r in rows if r[8]=="1"}
            history = [b+(volumes[b[0]],) for b in bars]
            plan["v3"] = (self.signal_factory or signal)(SYMBOLS[inst], history, tick)
        with self.lock:
            self.plans[inst] = plan
            if self.market_context:
                self._align(inst, end, history)
            q = self.quotes.get(inst)
            if q and "side" in plan and q["at"] >= end and breached(plan, q):
                plan["invalid"] = True

    def _align(self, inst, end, bars):
        # Called under lock. Do not expose an un-enriched proposal between REST responses.
        from .v33_policy import group, enrich

        symbol = SYMBOLS[inst]
        plan = self.plans[inst]
        self.closed_history[symbol] = (end, bars[-49:], plan.pop("v3", None))
        universe = group(symbol)
        if any(self.closed_history.get(sym, (0,))[0] != end for sym in universe):
            return
        histories = {sym: self.closed_history[sym][1] for sym in universe}
        for key, sym in SYMBOLS.items():
            if sym in histories and key in self.plans and self.plans[key]["until"] == end + PERIOD:
                candidate = self.closed_history[sym][2]
                self.plans[key]["v3"] = enrich(candidate, histories) if candidate else None

    def refresh(self, stop):
        with ThreadPoolExecutor(max_workers=4) as pool:
            while not stop.is_set():
                now = time.time()
                end = int(now) // PERIOD * PERIOD
                if now - self.checked >= 300:
                    try:
                        data = request_json("https://www.okx.com/api/v5/public/instruments?instType=SWAP", timeout=6)
                        if data["code"] != "0":
                            raise FeedError(data["code"])
                        ticks = instruments(data["data"])
                        specs = {r["instId"]: dict(contract=number(r["ctVal"],1e-12,1e10),
                                                  minimum=number(r["minSz"],1e-12,1e10),
                                                  lot=number(r["lotSz"],1e-12,1e10))
                                 for r in data["data"] if r["instId"] in ticks}
                        with self.lock:
                            self.specs = specs
                            for inst in list(self.plans):
                                if ticks.get(inst) != self.ticks.get(inst):
                                    del self.plans[inst]
                                    self.closed_history.pop(SYMBOLS[inst], None)
                            self.ticks, self.checked = ticks, time.time()
                    except ERRORS as exc:
                        print(f"OKX 合约列表重试 {exc}", flush=True)
                pending = []
                for inst, tick in self.ticks.items():
                    if self.plans.get(inst, {}).get("until", 0) <= end:
                        if stop.wait(0.14):
                            return
                        pending.append(pool.submit(self._load, inst, end, tick))
                for f in as_completed(pending):
                    try:
                        f.result()
                    except ERRORS:
                        pass  # Incomplete or missing data remains in sync state until next pass.
                stop.wait(4 if pending else min(10, max(1, end + PERIOD + 1 - time.time())))

    def run(self, stop):
        import websocket
        args = [{"channel": c, "instId": i} for i in SYMBOLS for c in ("tickers","mark-price","funding-rate")]
        if self.v3:
            args.extend({"channel":"trades","instId":i} for i in SYMBOLS)
        if hasattr(self, "book"):
            args.extend({"channel": "books5", "instId": i} for i in SYMBOLS)
        delay = 1
        while not stop.is_set():
            ws = None
            try:
                ws = websocket.create_connection(WS_URL, timeout=8)
                ws.send(json.dumps(dict(op="subscribe", args=args)))
                while not stop.is_set():
                    msg = json.loads(ws.recv())
                    arg = msg.get("arg", {})
                    if arg.get("channel") == "books5" and hasattr(self, "book"):
                        for row in msg.get("data", []):
                            self.book(arg["instId"], row, time.time())
                    if self.v3 and arg.get("channel") == "trades":
                        for row in msg.get("data", []):
                            if row.get("instId") == arg.get("instId"):
                                self.trade(row,time.time())
                    if arg.get("channel") in ("mark-price","funding-rate"):
                        for row in msg.get("data", []):
                            inst = row["instId"]
                            if inst not in SYMBOLS or inst != arg.get("instId"):
                                continue
                            at = number(row["ts"],1e12,1e13)/1000
                            with self.lock:
                                if arg["channel"] == "mark-price":
                                    self.marks[inst] = (at, number(row["markPx"],1e-10,1e9))
                                else:
                                    if self.v3:
                                        self.rates[inst] = number(row["fundingRate"],-1,1) if row.get("fundingRate") else None
                                    self.funding[inst] = (at, number(row["fundingTime"],1e12,1e13)/1000)
                    if arg.get("channel") == "tickers":
                        for row in msg.get("data", []):
                            if arg.get("instId") == row.get("instId"):
                                try:
                                    self.observe(row, time.time())
                                    delay = 1
                                except ERRORS:
                                    with self.lock:
                                        self.quotes.pop(arg.get("instId"), None)
            except ERRORS + (websocket.WebSocketException,) as exc:
                with self.lock:
                    self.quotes.clear()
                    if self.v3:
                        if hasattr(self, "disconnected"):
                            self.disconnected()
                        self.warm.clear()
                        self.flow.clear()
                        self.rates.clear()
                        self.marks.clear()
                        self.funding.clear()
                print(f"OKX 永续行情重连 {exc}", flush=True)
                stop.wait(delay)
                delay = min(15, delay * 2)
            finally:
                if ws:
                    ws.close(timeout=0.2)
