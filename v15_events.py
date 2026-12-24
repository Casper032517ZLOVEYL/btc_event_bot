"""Reconstruct the predeclared short universe from December books and trades."""

import json
import numpy as np
from . import v15_data as data, v11_replay, v13_data, v13_marks, v14_cache
from .v15_data import START, END, DAY, d
from .v4_replay import Event, first_update


def verify_volumes(bars, flows):
    matched = 0
    for s, day, kind in flows:
        raw = np.load(d.reduced(s, day, kind), allow_pickle=False)
        if raw.shape != (DAY, 2) or not np.isfinite(raw).all() or raw.min() < 0:
            raise ValueError(("bad flow", s, day))
        volumes = raw.reshape(288, 300, 2).sum(axis=(1, 2))
        for i, v in enumerate(volumes):
            at = day - 28800 + i * 300
            if START <= at < END:
                b = bars[s][(at - START + 6 * DAY) // 300]
                if b[0] != at or not np.isclose(v, b[5], rtol=1e-9, atol=1e-5):
                    raise ValueError(("volume mismatch", s, at))
                matched += 1
    return matched


def build():
    bars, specs, groups = data.setups()
    valid = v13_data.eligible(bars, groups)
    jobs = set().union(*(d.needed(x) for x in valid))
    flows = d.trade_jobs(groups)
    shapes = sum(map(len, groups.values()))
    if json.loads(data.MANIFEST.read_text()) != dict(
        plan=data.PLAN,
        books=list(map(list, sorted(jobs))),
        flows=list(map(list, sorted(flows))),
        shapes=shapes,
    ):
        raise ValueError("Holdout inputs differ from the archive manifest")
    matched = verify_volumes(bars, flows)
    events = []
    for ctx in valid:
        s, t = ctx[0].symbol, ctx[0].at
        calendar = (t // 28800 + 1) * 28800
        book = v11_replay.quotes(s, t, min(t + 14400, calendar - 60))
        if book is None:
            raise ValueError(("Stale order book", s, t))
        q = book[51:]
        vol = d.volume(s, t, bars)
        signal = d.Clock.confirmed(ctx, q[5:10], *vol[:30].sum(axis=0), book[0], specs[s]["tickSz"])
        if signal:
            lag = first_update(signal, q, vol[1:])
            if lag is not None:
                events.append(Event(signal, specs[s], q, lag, {}, v13_marks.marks(s, t), calendar))
    events.sort(key=lambda e: (e.s.at, e.s.symbol))
    audit = dict(
        shapes=shapes,
        pressure=len(valid),
        confirmed=len(events),
        books=len(jobs),
        flows=len(flows),
        matched=matched,
        manifest=v14_cache.digest(data.MANIFEST),
    )
    return events, audit
