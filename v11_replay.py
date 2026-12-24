"""Frozen hourly pullback replication, no wallet or trading endpoints."""

import json, csv
from collections import Counter
import numpy as np
from . import v11_data as d, v8_gate, v8_study, v10_replay
from .v4_replay import Event, days, first_update
from .v11_data import START, FIRST, END, TAIL, DAY, OUT, COINS, store


def quotes(sym, t, stop):
    chunks = []
    left = t - 51
    while left < stop:
        a = left // DAY * DAY
        q = np.load(d.reduced(sym, a, "book"), mmap_mode="r", allow_pickle=False)
        if q.shape != (DAY, 7):
            raise ValueError((sym, a))
        chunks.append(q[left - a : min(DAY, stop - a)])
        left = a + DAY
    block = np.concatenate(chunks)
    age = np.arange(t - 50, stop + 1) * 1000 - block[:, 0]
    if not np.isfinite(block).all() or np.any(age <= 0):
        raise ValueError(f"Invalid or future book {sym} {t}")
    valid = (age < 5000) & (block[:, 1] > 0) & (block[:, 2] > block[:, 1])
    if not valid[:61].all():
        return None
    return block


def replay(a, b, *, diagnostic=False):
    data, specs, groups = d.setups(a, b)
    events = []
    audit = Counter(hours=(b - a) // 3600 * len(COINS))
    books = set()
    marks = {}
    for sym in COINS:
        marks[sym] = {} if diagnostic else (v8_study.marks(sym, a, b) if a == FIRST else d.load(sym, a, b))
    for (sym, _), items in groups.items():
        spec = specs[sym]
        for ctx in items:
            audit["setups"] += 1
            t = ctx[0].at
            v = d.volume(sym, t, data)
            if not d.possible(ctx, v):
                continue
            audit["pressure"] += 1
            books.update(d.needed(ctx))
            calendar = (t // 28800 + 1) * 28800
            block = quotes(sym, t, min(t + 14400, calendar - 60))
            if block is None:
                audit["disconnected"] += 1
                continue
            q = block[51:]
            s = d.Clock.confirmed(ctx, q[5:10], *v[:30].sum(axis=0), block[0], spec["tickSz"])
            if s is None:
                continue
            lag = first_update(s, q, v[1:])
            if lag is not None:
                events.append(Event(s, spec, q, lag, {}, marks[sym], calendar))
    audit.update(book_days=len(books), trade_days=len(d.trade_jobs(groups)), signals=len(events))
    return sorted(events, key=lambda e: (e.s.at, e.s.symbol)), dict(audit)


def measure(rows, side, a, b):
    return v10_replay.measure([e for e in rows if e.s.side == side], "hold240", a, b)


def reference():
    d.verify()
    rows, audit = replay(FIRST, END)
    old = json.loads((OUT / "OKX-V10-dev.json").read_text())["runs"]["short"]
    check = measure(rows, -1, FIRST, END)
    if old["records"] != check["records"] or old["metrics"] != check["metrics"]:
        raise ValueError(("Reference mismatch", check["metrics"], old["metrics"]))
    print("reference", audit, check["metrics"]["trades"], flush=True)
    return check["metrics"]


def tail():
    bars, _, ctx = d.setups(TAIL - 28800, TAIL)
    if ctx:
        raise ValueError("Tail requires additional event replay")
    for sym in COINS:
        _, vol, valid = days(sym, TAIL - DAY, TAIL, bars[sym][-432:])
        if (~valid & (vol.sum(axis=1) > 0)).any():
            raise ValueError("Disconnected " + sym)
    return dict(hours=96, signals=0, matched_bars=12 * 96)


def run():
    old = reference()
    extra = tail()
    manifest = json.loads((OUT / "OKX-V11-data.json").read_text())
    if manifest["plan"] != d.PLAN:
        raise ValueError("Missing archive plan")
    rows, audit = replay(START, FIRST)
    if audit["book_days"] != len(manifest["books"]) or audit["trade_days"] != len(manifest["flows"]):
        raise ValueError("Archive coverage mismatch")
    result = dict(plan=d.PLAN, start=START, end=FIRST, audit=audit, reference=old, tail=extra)
    summary = dict(start=START, end=FIRST, book_days=audit["book_days"], symbols=len(COINS))
    for side, key in ((-1, "short"), (1, "long")):
        full = measure(rows, side, START, FIRST)
        w = [
            dict(measure(rows, side, t, t + 14 * DAY)["metrics"], start=t, end=t + 14 * DAY)
            for t in range(START, FIRST, 14 * DAY)
        ]
        m = full["metrics"]
        issues = v8_gate.raw_issues(w)
        if audit.get("disconnected") or not v8_gate.clean(m):
            issues.append("数据或风控异常")
        result[key] = dict(full, windows=w, issues=issues)
        summary[key] = {
            k: m[k] for k in ("net", "trades", "wins", "pf", "stress_net", "drawdown", "avg_net")
        }
        if side == -1:
            summary.update(issues=issues, status="rejected" if issues else "pending")
        print(key, m, issues)
    store(OUT / "OKX-V11-replay.json", result)
    with (OUT / "OKX-V11-trades.csv").open("w", newline="") as f:
        records = sorted(result["short"]["records"] + result["long"]["records"], key=lambda r: r["at"])
        if records:
            table = csv.DictWriter(f, fieldnames=list(records[0]))
            table.writeheader()
            table.writerows(records)
    store(OUT / "OKX-V11-summary.json", summary)
    progress_file = OUT / "OKX-V11-progress.json"
    if progress_file.exists():
        store(progress_file, dict(json.loads(progress_file.read_text()), status=summary["status"]))
    from .v11_report import write

    if all((OUT / file).exists() for file in ("Gate-twap-check.json", "Binance-index-check.json")):
        write()


def preview():
    """Ten complete trailing days, diagnostics only. Never feeds summary or selection."""
    from .v4_replay import order
    from .v4_marks import CACHE

    def price_ranges(sym, start, end):
        marks = {}
        for right in range(FIRST, start, -30000):
            if right - 30000 >= end:
                continue
            if not (CACHE / f"{sym}-{right}.json").exists():
                d.load(sym, right - 30000, right, True)
            marks.update(d.load(sym, right - 30000, right))
        return marks

    d.verify()
    begin = FIRST - 10 * DAY
    rows, audit = replay(begin, FIRST, diagnostic=True)
    for event in rows:
        if any(order(event, "limit", mult) for mult in (1, 2, 3)):
            event.marks = price_ranges(event.s.symbol, event.s.at, event.s.at + len(event.quotes) + 300)
    output = dict(plan=d.PLAN, diagnostic_only=True, start=begin, end=FIRST, audit=audit)
    for side, key in ((-1, "short"), (1, "long")):
        data = measure(rows, side, begin, FIRST)
        output[key] = data
        print(key, data["metrics"])
    store(OUT / "OKX-V11-interim.json", output)


if __name__ == "__main__":
    run()
