"""Join trades, depth, funding and marks without exposing exit paths to entry decisions."""

import json
from collections import Counter
from . import v16_data as data, v11_replay, v8_study, v13_marks
from .v16_data import d, p, DEV, TEST, DAY
from .v4_replay import Event, first_update
from .v3_policy import HORIZON
from .v14_policy import include


def confirm(ctx, block, vol, spec):
    # Only the first 13 seconds past the hour or quarter-hour can affect submission.
    q = block[51:64]
    tick = spec["tickSz"]
    s = d.Clock.confirmed(ctx, q[5:10], *vol[:30].sum(axis=0), block[0], tick)
    if s is None:
        return None
    include(s, "v11")
    lag = first_update(s, q, vol[1:])
    return None if lag is None else (s, lag)


def build(pair):
    bars, specs, groups, meta = data.scan(pair)
    flows = d.trade_jobs(groups)
    matched = data.verify_volumes(bars, flows, *pair)
    valid = data.eligible(bars, groups)
    books = set().union(*(d.needed(x) for x in valid))
    stats = Counter(
        setups=len(meta), books=len(books), flows=len(flows), volume_bins=matched, eligible=len(valid)
    )
    if pair == TEST:
        expected = dict(plan=data.PLAN, books=sorted(books), flows=sorted(flows), shapes=len(meta))
        if json.loads(data.MANIFEST.read_text()) != json.loads(json.dumps(expected)):
            raise ValueError("Incomplete independent archive")
    marks = {}
    rows = {k: [] for k in (("v11", "raw", "v16") if pair == DEV else ("v11", "v16"))}
    ratios = {}
    for x in sorted(valid, key=lambda z: (z[0].at, z[0].symbol)):
        sym, t = x[0].symbol, x[0].at
        calendar = (t // 28800 + 1) * 28800
        if calendar <= t + HORIZON * 300 + 60:
            stats["funding_exclusions"] += 1
            continue
        ctrl, candidate, space = meta[sym, t]
        spec = specs[sym]
        vol = d.volume(sym, t, bars)
        book = v11_replay.quotes(sym, t, min(t + 14400, calendar - 60))
        if book is None:
            raise ValueError(("Stale quote", sym, t))
        q = book[51:]
        for ctx, base in ((ctrl, True), (candidate, False)):
            if ctx is None:
                continue
            hit = confirm(ctx, book[:64], vol, spec)
            if not hit:
                continue
            s, lag = hit
            if pair == DEV:
                if sym not in marks:
                    marks[sym] = v8_study.marks(sym, *pair)
                mark = marks[sym]
            else:
                mark = v13_marks.marks(sym, t)
            event = Event(s, spec, q, lag, {}, mark, calendar)
            if base:
                rows["v11"].append(event)
            else:
                ratio = p.ratio(s, space, spec["tickSz"], q[lag - 1], t + lag)
                ratios[sym, t] = ratio
                if pair == DEV:
                    rows["raw"].append(event)
                if ratio >= p.MULTIPLE:
                    rows["v16"].append(event)
                else:
                    stats["rejected_room"] += 1
    return rows, ratios, dict(stats)
