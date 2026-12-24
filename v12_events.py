"""Construct matched entry queues. Closed inputs are isolated from execution paths."""

from collections import Counter
import numpy as np
from . import v11_data as archive, v8_study, v12_policy as policy
from .v12_history import JAN, STOP, CACHE, COINS, read, load, verify, DAY, TAIL
from .v11_data import FIRST, END
from .v4_replay import Event, days, first_update
from .v9_policy import Clock
from .v34_study import quote_ok


def validated_history(fresh):
    if not fresh:
        left, specs = archive.histories(FIRST, END)
        right, same = archive.histories(END, TAIL)
        if same != specs:
            raise ValueError("Specification mismatch")
        for sym in COINS:
            if left[sym][-1728:] != right[sym][:1728]:
                raise ValueError("Historical overlap differs " + sym)
            left[sym].extend(right[sym][1728:])
        return left, specs
    data = {}
    specs = read(CACHE, "specs")
    _, prior = archive.histories(END, TAIL)
    for sym in COINS:
        if specs[sym] != prior[sym]:
            raise ValueError("Changed grid " + sym)
        data[sym] = [r for r in read(CACHE / "december", sym) if r[0] < STOP]
        f = read(CACHE / "december", sym + "-funding")
        if any(not np.isfinite(f[str(t)]) for t in range(TAIL, STOP + 1, 28800)):
            raise ValueError("Funding")
    return data, specs


def check(data, a, b):
    expected = list(range(a - 6 * DAY, b, 300))
    if set(data) != set(COINS) or any([r[0] for r in x] != expected for x in data.values()):
        raise ValueError("Incomplete history or warmup")
    return Clock(60, data)


def contexts(data, clock, sym, i, tick, names):
    t = data[sym][i][0]
    peers = {k: v[i - 49 : i] for k, v in data.items()}
    past = data[sym][i - 144 : i]
    raw = policy.proposals(sym, past, tick, peers, clock.bars[sym])
    if policy.CONTROL in names and t % 3600 == 0:
        base = clock.context(sym, past, tick, peers, peers["BTC"])
        if base and base[0].features[0] == 1 and base[0].side == -1:
            raw[policy.CONTROL] = base
    return {k: v for k, v in raw.items() if k in names}


def complete(sym, a, b, series):
    # Full-day grid for all symbols, not just days selected by previous strategies.
    q, flow, valid = days(sym, a, b, series[-(144 + (b - a) // 300) :])
    if np.any((~valid) & (flow.sum(axis=1) > 0)):
        raise ValueError("Trades without a fresh quote " + sym)
    if np.any(q[:, 0] >= np.arange(a + 1, b + 1) * 1000):
        raise ValueError("Lookahead quote " + sym)
    if a == FIRST:
        marks = v8_study.marks(sym, FIRST, END)
        marks.update(load(sym, END, TAIL))
    else:
        marks = load(sym, a, b)
    if set(marks) != set(range(a, b, 300)):
        raise ValueError("Incomplete marks")
    return q, flow, valid, marks


def generate(fresh, names):
    verify()
    a, b = (TAIL, STOP) if fresh else (FIRST, TAIL)
    data, specs = validated_history(fresh)
    clock = check(data, a, b)
    queues = {k: [] for k in names}
    audit = Counter()
    for sym in COINS:
        spec = specs[sym]
        tick = spec["tickSz"]
        start = a if not fresh else a - DAY
        q, flow, valid, marks = complete(sym, a, b, data[sym])
        if fresh:
            prev, vol, ok = days(sym, start, a, data[sym][-432 - (b - a) // 300 : -(b - a) // 300])
            q = np.concatenate((prev[-51:], q))
            flow = np.concatenate((vol[-51:], flow))
            valid = np.concatenate((ok[-51:], valid))
        audit["seconds"] += b - a
        audit["stale"] += int((~valid).sum())
        for t in range(a, b, 900):
            if t == FIRST:
                continue
            calendar = (t // 28800 + 1) * 28800
            if calendar <= t + 1860 or min(t + 14400, calendar - 60) >= b:
                continue
            j = t - a + (51 if fresh else 0)
            audit["checks"] += 1
            i = (t - a + 6 * DAY) // 300
            for k, ctx in contexts(data, clock, sym, i, tick, names).items():
                audit[k + "_raw"] += 1
                if not valid[j - 51 : j + 10].all():
                    audit["stale_rejected"] += 1
                    continue
                s = clock.confirmed(
                    ctx, q[j + 5 : j + 10], *flow[j - 20 : j + 10].sum(axis=0), q[j - 51], tick
                )
                if not s:
                    continue
                horizon = min(14400, calendar - 60 - t)
                path = q[j : j + horizon]
                lag = first_update(s, path, flow[j - 19 : j + 13])
                if lag is None:
                    continue
                queues[k].append(Event(s, spec, path.copy(), lag, {}, marks, calendar))
        print("verified", sym, flush=True)
        del q, flow
    for events in queues.values():
        events.sort(key=lambda e: (e.s.at, e.s.symbol))
    return queues, dict(audit)


def independent_direction(key):
    verify()
    a, b = JAN, JAN + 42 * DAY
    data = {s: read(CACHE / "january", s) for s in COINS}
    clock = check(data, a, b)
    specs = read(CACHE, "specs")
    records = []
    for sym in COINS:
        busy = a
        for t in range(a, b, 900):
            # Enter only after five more minutes. Exclude assumed funding boundaries.
            if t < busy or t + 2100 >= min(b, (t // 28800 + 1) * 28800):
                continue
            i = (t - a + 6 * DAY) // 300
            setup = contexts(data, clock, sym, i, specs[sym]["tickSz"], {key}).get(key)
            if setup:
                s = setup[0]
                delta = 10000 * s.side * (data[sym][i + 7][1] / data[sym][i + 1][1] - 1)
                records.append(dict(symbol=sym, at=t, bp=delta))
                busy = t + 2100
    return sorted(records, key=lambda r: (r["at"], r["symbol"]))
