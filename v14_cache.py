"""Reusable verified V11 events. Policy experiments never change the event universe."""

from dataclasses import asdict
from pathlib import Path
import hashlib, json, os, time
import numpy as np
from . import v13_replay as old, v11_replay as ref, v14_data as data
from .v14_data import CACHE, OUT, DAY, d, START, END, MANIFEST
from .v3_policy import Signal
from .v4_replay import Event, first_update


def holdout():
    bars, specs, groups = data.setups()
    valid = old.archive.eligible(bars, groups)
    jobs = set().union(*(d.needed(x) for x in valid))
    flows = d.trade_jobs(groups)
    audit = dict(
        plan=data.PLAN,
        books=list(map(list, sorted(jobs))),
        flows=list(map(list, sorted(flows))),
        shapes=sum(map(len, groups.values())),
    )
    if audit != json.loads(MANIFEST.read_text()):
        raise ValueError("Holdout manifest mismatch")
    matched = 0
    for s, t, k in flows:
        volumes = np.load(d.reduced(s, t, k), allow_pickle=False).reshape(288, 300, 2).sum(axis=(1, 2))
        for i, v in enumerate(volumes):
            at = t - 28800 + i * 300
            if START <= at < END:
                b = bars[s][(at - START + 6 * DAY) // 300]
                if b[0] != at or not np.isclose(v, b[5], rtol=1e-9, atol=1e-5):
                    raise ValueError((s, at, "volume mismatch"))
                matched += 1
    events = []
    for ctx in valid:
        s, t = ctx[0].symbol, ctx[0].at
        calendar = (t // 28800 + 1) * 28800
        book = ref.quotes(s, t, min(t + 14400, calendar - 60))
        if book is None:
            raise ValueError(("Stale order book", s, t))
        q = book[51:]
        vol = d.volume(s, t, bars)
        signal = d.Clock.confirmed(ctx, q[5:10], *vol[:30].sum(axis=0), book[0], specs[s]["tickSz"])
        if not signal:
            continue
        lag = first_update(signal, q, vol[1:])
        if lag is not None:
            events.append(Event(signal, specs[s], q, lag, {}, old.v13_marks.marks(s, t), calendar))
    return sorted(events, key=lambda e: (e.s.at, e.s.symbol)), dict(
        shapes=audit["shapes"],
        confirmed=len(events),
        flow=len(flows),
        matched=matched,
        books=len(jobs),
        pressure=len(valid),
    )


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def signature():
    mods = old.identity()
    for name in (
        "v14_cache",
        "v14_data",
        "v34_data",
        "v4_collect",
        "okx_swaps",
        "v32_data",
        "v32_policy",
    ):
        mods[name] = digest(Path(__file__).with_name(name + ".py"))
    mods["tiers"] = digest(Path(__file__).with_name("v6_tiers.json"))
    return hashlib.sha256(json.dumps(mods, sort_keys=True).encode()).hexdigest()


def save(path, events, audit, source):
    info = dict(source=source, audit=audit, events=[])
    books = {}
    for i, e in enumerate(events):
        books[str(i)] = e.quotes
        marks = {
            str(t): e.marks[t] for t in range(e.s.at, e.s.at + len(e.quotes) + 1, 300) if t in e.marks
        }
        info["events"].append(
            dict(signal=asdict(e.s), spec=e.spec, lag=e.lag, calendar=e.calendar, marks=marks)
        )
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as f:
        np.savez(f, info=json.dumps(info, allow_nan=False), **books)
    tmp.replace(path)
    path.with_suffix(".sha256").write_text(digest(path))


def load(path, source):
    if digest(path) != path.with_suffix(".sha256").read_text():
        raise ValueError("Cache corrupted")
    events = []
    with np.load(path, allow_pickle=False) as z:
        m = json.loads(z["info"].item())
        if m["source"] != source:
            raise ValueError("Wrong cache source")
        for i, row in enumerate(m["events"]):
            fields = row["signal"]
            fields["features"] = tuple(fields["features"])
            s = Signal(**fields)
            q = z[str(i)]
            q.flags.writeable = False
            events.append(
                Event(
                    s,
                    row["spec"],
                    q,
                    row["lag"],
                    {},
                    {int(t): v for t, v in row["marks"].items()},
                    row["calendar"],
                )
            )
    return events, m["audit"]


def panel(a, b):
    data.verify()
    if (a, b) not in (*old.PERIODS, (START, END)):
        raise ValueError("Invalid block")
    CACHE.mkdir(exist_ok=True)
    source = signature()
    path = CACHE / f"signals-{a}-{b}-{source[:16]}.npz"
    if not path.exists():
        if a == START:
            events, audit = holdout()
        elif a == old.START:
            events, audit, _ = old.additional()
        else:
            events, audit = ref.replay(a, b)
        if audit.get("disconnected"):
            raise ValueError("Missing quotes")
        save(path, [e for e in events if e.s.side == -1], audit, source)
    events, audit = load(path, source)
    if any(not a <= e.s.at < b or e.s.side != -1 or e.s.features[0] != 1 for e in events):
        raise ValueError("Invalid cached event")
    return events, audit, digest(path)


if __name__ == "__main__":
    for a, b in old.PERIODS:
        t = time.monotonic()
        events, _, _ = panel(a, b)
        cold = time.monotonic() - t
        t = time.monotonic()
        again, _, _ = panel(a, b)
        print(a, len(events), cold, time.monotonic() - t, flush=True)
