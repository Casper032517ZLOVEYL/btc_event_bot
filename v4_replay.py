"""V4: align public observations, calculate labels, and replay constrained portfolios."""

from collections import Counter
from dataclasses import dataclass
from statistics import mean
from math import isfinite
import numpy as np
from . import v34_books, v34_flow, v4_marks
from .v34_data import DAY, START, END
from .v32_data import read, ROOT, LAST
from .v34_study import inputs, first_update, quote_ok, Opportunity
from .v33_policy import group
from .v4_policy import context, confirmed, Limits, sizing, Runner
from .v3_policy import adverse, Position, HORIZON, entry_filter
from .swap_paper import CAPITAL, FEE
from .okx_swaps import COINS

HOLD = HORIZON * 300


@dataclass
class Event(Opportunity):
    marks: object
    calendar: int

    @property
    def asset(self):
        return "coin" if self.s.symbol in COINS else "equity"


def days(sym, start, end, history):
    if start % DAY or end <= start or end % 300:
        raise ValueError("Archive must start at UTC midnight and end on a closed bar")

    def load_day(path, columns):
        data = np.load(path, allow_pickle=False)
        if data.shape != (DAY, columns):
            raise ValueError(f"Invalid daily grid {path}")
        return data

    books = np.concatenate(
        [load_day(v34_books.path(sym, t), 7) for t in range(start, end, DAY)]
    )[: end - start]
    # UTC+8 archive boundaries. A partial day ending at 16:00 UTC needs no next file.
    volume = np.concatenate(
        [load_day(v34_flow.path(sym, t), 2) for t in range(start, end + 28800, DAY)]
    )[28800 : 28800 + end - start]
    if (
        books.shape != (end - start, 7)
        or volume.shape != (end - start, 2)
        or not np.isfinite(books).all()
        or not np.isfinite(volume).all()
        or np.any(volume < 0)
    ):
        raise ValueError("invalid grid " + sym)
    actual = volume.reshape(-1, 300, 2).sum(axis=(1, 2))
    conflicts = int(
        np.count_nonzero(~np.isclose(actual, [r[5] for r in history[144:]], atol=1e-5, rtol=1e-9))
    )
    if conflicts:
        raise ValueError(f"{sym}: {conflicts} volume conflicts")
    times = np.arange(start + 1, end + 1) * 1000 - books[:, 0]
    valid = (times > 0) & (times < 5000) & (books[:, 1] > 0) & (books[:, 2] > books[:, 1])
    return books, volume, valid


def generate(symbols, start=START, end=END, check_marks=True, fresh=None, *, policy=None, mark_loader=None):
    build = policy.context if policy else context
    decide = policy.confirmed if policy else confirmed
    if fresh:
        groups = [fresh]
        specs = read(fresh, "specs")
        histories = {}
        for sym in symbols:
            series = read(fresh, sym)
            if policy and getattr(policy, "partial_archive", False):
                series = [r for r in series if r[0] < end]
            histories[sym] = series[-((end - start) // 300 + 144) :]
        if any([r[0] for r in bars] != list(range(start - 43200, end, 300)) for bars in histories.values()):
            raise ValueError("Incomplete blind history")
    else:
        histories, specs = inputs(start, end)
        groups = [ROOT / f"bars-{t}-28" for t in (LAST - 28 * DAY, LAST)]
    funding = [read(f, "funding") for f in groups]
    old = read(groups[0], "specs")
    data = []
    audit = {}
    for sym in symbols:
        extras = {}
        if policy and hasattr(policy, "published"):
            settled = {}
            for f in funding:
                for stamp, rate in f[sym].items():
                    if not isfinite(rate) or settled.get(int(stamp), rate) != rate:
                        raise ValueError("Invalid settled funding " + sym)
                    settled[int(stamp)] = rate
            if start - 28800 not in settled:
                raise ValueError("Missing previous funding " + sym)
            extras["settled"] = settled
        times = {
            int(k) for f in funding for k, v in f[sym].items() if start <= int(k) <= end and isfinite(v)
        }
        if times != set(range(start, end + 1, 28800)) or specs[sym] != old[sym]:
            raise ValueError("calendar or specs " + sym)
        bars = histories[sym]
        books, vol, valid = days(sym, start, end, bars)
        marks = {}
        if check_marks:
            if mark_loader:
                marks = mark_loader(sym, start, end)
            else:
                marks = v4_marks.load(sym, start, end) if fresh else v4_marks.load(sym)
        tick = specs[sym]["tickSz"]
        stale_trades = int(np.count_nonzero((~valid) & (vol.sum(axis=1) > 0)))
        jumps = sum(abs(b[1] / a[4] - 1) > 0.05 for a, b in zip(bars, bars[1:]))
        counts = Counter(
            seconds=len(valid),
            stale=int((~valid).sum()),
            matched_bars=len(bars) - 144,
            price_breaks=jumps,
            stale_with_trades=stale_trades,
        )
        for i in range(145, len(bars) - 6):
            j = (i - 144) * 300
            ctx = build(
                sym,
                bars[i - 144 : i],
                tick,
                {k: histories[k][i - 49 : i] for k in group(sym)},
                histories["BTC"][i - 13 : i],
                **extras,
            )
            if not ctx:
                continue
            counts["setup"] += 1
            if not valid[j - 51 : j + 10].all():
                counts["disconnected"] += 1
                continue
            q = books[j : j + 1815]
            s = decide(ctx, q[5:10], *vol[j - 20 : j + 10].sum(axis=0), books[j - 51], tick)
            if not s:
                continue
            counts["confirmed"] += 1
            lag = first_update(s, q, vol[j - 19 : j + 13])
            if lag is None:
                continue
            calendar = (s.at // 28800 + 1) * 28800
            if calendar <= s.at + HOLD + 60:
                counts["funding_skip"] += 1
                continue
            # Copy only the execution horizon, release daily grids after each symbol.
            if policy and hasattr(policy, "quote_horizon"):
                length = min(policy.quote_horizon(s), calendar - 60 - s.at)
                q = books[j : j + length]
            data.append(Event(s, specs[sym], q.copy(), lag, {}, marks, calendar))
            counts["eligible"] += 1
        audit[sym] = dict(counts)
        print(sym, dict(counts), flush=True)
    return sorted(data, key=lambda e: (e.s.at, e.s.symbol)), audit


def order(e, execution, mult):
    s = e.s
    tick = e.spec["tickSz"]
    initial = e.quotes[e.lag - 1]
    idx = 2 if s.side > 0 else 1
    if execution == "market":
        px = adverse(initial[idx], s.side, tick, mult)
        row = initial
        lag = e.lag
    else:
        # Rest on our side of the book. Never award a fill on a touch.
        px = float(initial[3 - idx])
        if not entry_filter(s, px, e.calendar):
            return None
        for lag in range(e.lag + 1, e.lag + 31):
            row = e.quotes[lag - 1]
            if not quote_ok(row, s.at + lag):
                return None
            if (px - adverse(row[idx], s.side, tick, mult)) * s.side >= 0.999999 * tick:
                break
        else:
            return None
    if not entry_filter(s, px, e.calendar):
        return None
    return s.at + lag, px, min(float(row[idx + 2]), s.features[-1])


def quote(e, now):
    row = e.quotes[now - e.s.at - 1]
    if quote_ok(row, now):
        return float(row[1 if e.s.side > 0 else 2])
    return None


def open_position(e, mode, px, qty):
    return (Runner if mode == "runner" else Position).open(e.s, px, qty, e.spec, mode)


def label(e, execution, mode):
    fill = order(e, execution, 1)
    if not fill:
        return None
    at, px, depth = fill
    terms = sizing(e.s, px, e.spec, depth, CAPITAL, CAPITAL, 0)
    if not terms:
        return None
    qty = terms[0]
    p = open_position(e, mode, px, qty)
    for t in range(at + 1, e.s.at + HOLD + 1):
        x = quote(e, t)
        if x is None:
            return None
        reason = p.advance(t, x, x, x, x)
        if reason:
            return p.net / (qty * e.s.distance), int(reason[1] == "止损" and t - at <= 900 and p.net < 0)
    raise ValueError("unclosed label")


def potential_liquidation(e, px, lev, mmr, opened, closed):
    # Whole bars on either boundary deliberately overestimate possible breaches.
    for t in range(opened // 300 * 300, closed // 300 * 300 + 1, 300):
        if t not in e.marks:
            return None
        mark = e.marks[t][int(e.s.side < 0)]
        if px / lev + e.s.side * (mark - px) <= mark * (mmr + FEE):
            return True
    return False


def metrics(records, dd, errors, skips):
    v = [r["net"] for r in records]
    gains = [x for x in v if x > 0]
    losses = [-x for x in v if x < 0]
    clusters = 0
    until = -1
    for r in sorted(records, key=lambda r: r["at"]):
        if r["at"] >= until:
            clusters += 1
        until = max(until, r["closed"])
    corr = None
    if len(v) > 2 and np.std(v[1:]) > 0 and np.std(v[:-1]) > 0:
        corr = float(np.corrcoef(v[1:], v[:-1])[0, 1])
    return dict(
        lag_one_correlation=corr,
        trades=len(v),
        wins=len(gains),
        net=sum(v),
        win_rate=len(gains) / len(v) if v else None,
        payoff=mean(gains) / mean(losses) if gains and losses else None,
        pf=sum(gains) / sum(losses) if losses else None,
        fees=sum(t["fees"] for t in records),
        avg_net=mean(v) if v else None,
        drawdown=dd,
        clusters=clusters,
        early_stops=[
            sum(t["reason"] == "止损" and t["closed"] - t["at"] <= m * 60 for t in records)
            for m in (5, 10, 15)
        ],
        flags=dict(errors),
        skips=dict(skips),
    )


def simulate(scored, execution, mode, mult, *, attribution=None, engine=None):
    size = engine.sizing if engine else sizing
    create = engine.open_position if engine else open_position
    costs = {}
    queue = {}
    skips = Counter()
    errors = Counter()
    for ev, e in scored:
        fill = order(e, execution, mult)
        if fill:
            t, px, depth = fill
            queue.setdefault(t, []).append((ev, e, px, depth))
        else:
            skips["unfilled"] += 1
    steps = iter(sorted(queue))
    next_entry = next(steps, None)
    active = []
    records = []
    balance = CAPITAL
    limits = Limits()
    dd = 0.0
    t = 0
    while active or next_entry is not None:
        if not active:
            t = next_entry
        equity = balance
        keep = []
        margin = reserved = 0.0
        stale = False
        for e, p, at, lev, mmr, unit in active:
            x = quote(e, t)
            if x is None:
                errors["gap"] += 1
                if t >= e.s.at + (p.timeout if engine else HOLD):
                    errors["unsettled"] += 1
                    return metrics(records, dd, errors, skips), records
                stale = True
                keep.append((e, p, at, lev, mmr, unit))
                continue
            before = p.left
            result = p.advance(t, x, x, x, x, mult, force="风险暂停" if limits.halted else None)
            if attribution and p.left < before:
                costs[id(p)].exit(t, before - p.left)
            if result:
                issue = potential_liquidation(e, p.entry, lev, mmr, at, t)
                if issue is not False:
                    errors["missing_mark" if issue is None else "possible_liquidation"] += 1
                if t >= e.calendar:
                    errors["funding"] += 1
                balance += p.net
                equity += p.net
                limits.close(t, p.signal, p.net)
                records.append(
                    dict(
                        at=at,
                        closed=t,
                        symbol=e.s.symbol,
                        side=e.s.side,
                        net=p.net,
                        fees=p.fees,
                        reason=result[1],
                        qty=p.qty,
                        lev=lev,
                        **(costs.pop(id(p)).result(p) if attribution else {}),
                    )
                )
            else:
                mark = adverse(x, -e.s.side, p.tick, mult)
                equity += p.net + p.left * (
                    (mark - p.entry) * p.signal.side - (mark + p.entry) * FEE * mult
                )
                margin += p.left * p.entry * (1 / lev + FEE * mult)
                reserved += unit * p.left
                keep.append((e, p, at, lev, mmr, unit))
        active = keep
        if not stale:
            limits.observe(t, equity)
            dd = max(dd, 1 - equity / limits.peak)
        if next_entry == t:
            for ev, e, px, depth in sorted(queue[t], key=lambda z: (-z[0], z[1].s.symbol)):
                if stale or not limits.allowed(t, e.s, [r[1] for r in active]):
                    skips["risk"] += 1
                    continue
                cash = min(balance, equity)
                terms = size(e.s, px, e.spec, depth, cash, cash - margin, reserved, mult)
                if not terms:
                    skips["size"] += 1
                    continue
                qty, lev, mmr, unit = terms
                p = create(e, mode, px, qty)
                if attribution:
                    costs[id(p)] = attribution(e, t, p, execution)
                active.append((e, p, t, lev, mmr, unit))
                margin += qty * px * (1 / lev + FEE * mult)
                reserved += unit * qty
                mark = adverse(quote(e, t), -e.s.side, p.tick, mult)
                equity += qty * ((mark - px) * e.s.side - (mark + px) * FEE * mult)
                limits.observe(t, equity)
                dd = max(dd, 1 - equity / limits.peak)
            next_entry = next(steps, None)
        t += 1
    return metrics(records, dd, errors, skips), records
