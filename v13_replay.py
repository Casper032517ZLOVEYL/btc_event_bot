"""Isolated V11/V13 comparisons on fixed 42-day panels. Never writes wallet state."""

import hashlib, json
from collections import Counter, defaultdict
from math import isclose
from pathlib import Path
from . import (
    v13_data as archive,
    v13_policy as policy,
    v13_funding,
    v13_marks,
    v11_replay as ref,
    v8_gate,
)
from .v13_data import START, END, d, verify, DAY, OUT, COINS, PLAN
from .v9_policy import aggregate
from .v4_replay import Event, first_update
from .v5_raw import total

PERIODS = ((START, END), (END, d.FIRST), (d.FIRST, d.END))
OUTPUT = OUT / "OKX-V13-replay.json"
LOCK = OUT / "OKX-V13-frozen.json"


def identity():
    verify()
    modules = (
        "v13_data",
        "v13_policy",
        "v13_funding",
        "v13_marks",
        "v13_replay",
        "v11_replay",
        "v11_data",
        "v10_replay",
        "v10_policy",
        "v9_replay",
        "v9_policy",
        "v8_policy",
        "v8_gate",
        "v8_study",
        "v7_history",
        "v6_policy",
        "v5_policy",
        "v5_raw",
        "v4_policy",
        "v4_replay",
        "v4_marks",
        "v34_policy",
        "v34_study",
        "v34_books",
        "v34_flow",
        "v33_policy",
        "v3_policy",
        "swap_paper",
    )
    return {
        k: hashlib.sha256(Path(__file__).with_name(k + ".py").read_bytes()).hexdigest() for k in modules
    }


def freeze():
    info = dict(plan=PLAN, sources=identity())
    with LOCK.open("x") as f:
        json.dump(info, f)


def frozen():
    if json.loads(LOCK.read_text()) != dict(plan=PLAN, sources=identity()):
        raise ValueError("Frozen sources differ")


def market(btc, a, b):
    hourly = aggregate(btc, 60)
    if [r[0] for r in hourly] != list(range(a - 6 * DAY, b, 3600)):
        raise ValueError("Missing BTC hours")
    return {
        hourly[i][0]: policy.classify(hourly[i - 24 : i], hourly[i][0]) for i in range(144, len(hourly))
    }


def additional():
    data, specs, groups = archive.inputs()
    manifest = json.loads(archive.MANIFEST.read_text())
    items = archive.eligible(data, groups)
    books = set().union(*(d.needed(ctx) for ctx in items))
    flows = d.trade_jobs(groups)
    if manifest != dict(
        plan=PLAN, flows=list(map(list, sorted(flows))), books=list(map(list, sorted(books))), ready=True
    ):
        raise ValueError("Incomplete coverage")
    calendars = {s: v13_funding.calendar(s) for s in COINS}
    events = []
    audit = dict(
        hours=len(COINS) * 42 * 24,
        short_shapes=sum(map(len, groups.values())),
        pressure=len(items),
        books=len(books),
        flow=len(flows),
        funding_dates=sum(map(len, calendars.values())),
        disconnected=0,
    )
    for ctx in items:
        t, s = ctx[0].at, ctx[0].symbol
        spec = specs[s]
        vol = d.volume(s, t, data)
        calendar = min(k for k in calendars[s] if k > t)
        block = ref.quotes(s, t, min(t + 14400, calendar - 60))
        if block is None:
            audit["disconnected"] += 1
            continue
        q = block[51:]
        signal = d.Clock.confirmed(ctx, q[5:10], *vol[:30].sum(axis=0), block[0], spec["tickSz"])
        if not signal:
            continue
        lag = first_update(signal, q, vol[1:])
        if lag is not None:
            events.append(Event(signal, spec, q, lag, {}, v13_marks.marks(s, t), calendar))
    return sorted(events, key=lambda e: (e.s.at, e.s.symbol)), audit, data["BTC"]


def summarize(records):
    vals = [t["net"] for t in records]
    wins = [v for v in vals if v > 0]
    losses = [-v for v in vals if v < 0]
    daily = defaultdict(float)
    for t in records:
        daily[t["at"] // DAY] += t["net"]
    return dict(
        trades=len(vals),
        wins=len(wins),
        net=sum(vals),
        gross=sum(t["gross"] for t in records),
        rate=len(wins) / len(vals) if vals else None,
        pf=sum(wins) / sum(losses) if losses else None,
        payoff=sum(wins) * len(losses) / (len(wins) * sum(losses)) if wins and losses else None,
        without_best_day=sum(vals) - max(daily.values(), default=0),
    )


def evaluate(events, states, a, b):
    full = ref.measure(events, -1, a, b)
    m, records = full["metrics"], full["records"]
    totals = total(records, m)
    if not isclose(totals["fees"], m["fees"], abs_tol=1e-7) or len(records) != m["trades"]:
        raise ValueError("Cost reconciliation failed")
    lookup = {(e.s.symbol, e.s.at): e for e in events}
    if len(lookup) != len(events):
        raise ValueError("Duplicate signal")
    for t in records:
        at = t["at"] // 3600 * 3600
        e = lookup[t["symbol"], at]
        if not at < t["at"] <= at + 43 or t["closed"] >= e.calendar or t["side"] != -1:
            raise ValueError("Bad fill")
        t.update(signal_time=at, state=states[at], relative=e.s.features[policy.EXCESS])
    for state in policy.STATES:
        if sum(x["state"] == state for x in records) > sum(states[e.s.at] == state for e in events):
            raise ValueError("State mismatch")
    windows = []
    for t in range(a, b, 14 * DAY):
        end = t + 14 * DAY
        windows.append(dict(ref.measure(events, -1, t, end)["metrics"], start=t, end=end))
    full.update(
        windows=windows,
        signals_by_state=dict(Counter(states[e.s.at] for e in events)),
        states={state: summarize([t for t in records if t["state"] == state]) for state in policy.STATES},
    )
    return full


def period(a, b):
    if a == START:
        events, audit, btc = additional()
    else:
        events, audit = ref.replay(a, b)
        events = [e for e in events if e.s.side == -1]
        btc = d.histories(a, b)[0]["BTC"]
        key = "short" if a == END else "runs"
        old = json.loads((OUT / ("OKX-V11-replay.json" if a == END else "OKX-V10-dev.json")).read_text())[
            key
        ]
        if key == "runs":
            old = old["short"]
        check = ref.measure(events, -1, a, b)
        if any(old[k] != check[k] for k in ("metrics", "records")):
            raise ValueError("Baseline diverged")
    states = market(btc, a, b)
    candidate = [e for e in events if policy.accepts(e.s, states[e.s.at])]
    return dict(
        start=a,
        end=b,
        audit=audit,
        hours=dict(Counter(states.values())),
        base=evaluate(events, states, a, b),
        filtered=evaluate(candidate, states, a, b),
    )


def issues(panels):
    if [(x["start"], x["end"]) for x in panels] != list(PERIODS):
        raise ValueError("Missing periods")
    result = v8_gate.raw_issues([x["filtered"]["metrics"] for x in panels])
    if any(
        x["audit"].get("disconnected")
        or any(
            not v8_gate.clean(m)
            for k in ("base", "filtered")
            for m in [x[k]["metrics"], *x[k]["windows"]]
        )
        for x in panels
    ):
        result.append("数据或风控异常")
    first = panels[0]
    new = first["filtered"]
    if new["metrics"]["net"] <= 0 or new["metrics"]["stress_net"] <= 0:
        result.append("新增期净额或双倍成本未盈利")
    if new["metrics"]["net"] <= first["base"]["metrics"]["net"]:
        result.append("新增期未超过原版")
    if summarize(new["records"])["without_best_day"] <= 0:
        result.append("新增期剔除最佳日后未盈利")
    for state, label in (("range", "震荡"), ("down", "下跌")):
        net = [x["filtered"]["states"][state]["net"] for x in panels]
        if sum(v > 0 for v in net) < 2 or sum(net) <= 0:
            result.append(label + "行情盈利持续性不足")
    return result


def run():
    frozen()
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    panels = [period(*p) for p in PERIODS]
    failed = issues(panels)
    frozen()
    with OUTPUT.open("x") as f:
        json.dump(
            dict(plan=PLAN, panels=panels, issues=failed, formal=False, wallet_changed=False),
            f,
            allow_nan=False,
        )
    print(failed)


if __name__ == "__main__":
    run()
