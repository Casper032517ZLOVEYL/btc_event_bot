"""One fixed comparison on V16 research data and a later, disjoint OKX panel."""

import json
import sys
from collections import defaultdict
from math import floor, isfinite
from pathlib import Path
import numpy as np
from . import v16_replay as v, v19_data as data, v19_policy as policy, swap_paper as paper
from .v14_policy import CHECKEXIT
from .v6_policy import sizing
from .v19_data import TEST, DAY, digest

DEV = v.DEV
OUT = v.OUT
LOCK = OUT / "OKX-V19-frozen.json"
DEVELOPMENT = OUT / "OKX-V19-development.json"
HOLDOUT = OUT / "OKX-V19-holdout.json"
V16_SHA = "cb6e97945ad3fa0341562a5443b708532a6de7cb863dab68c786b4018e5e3864"


def identity():
    data.verify()
    if digest(v.DEVELOPMENT) != V16_SHA:
        raise ValueError("Original V16 development archive required")
    return dict(
        plan=data.PLAN,
        rule=data.RULE,
        v16=V16_SHA,
        current=v.source(),
        files={
            name: digest(Path(__file__).with_name(name))
            for name in (
                "v19_replay.py",
                "v19_data.py",
                "v16_replay.py",
                "v14_replay.py",
                "v14_report.py",
                "v14_policy.py",
                "okx_paper_tiers.json",
                "v3_history.py",
            )
        },
    )


def check():
    if json.loads(LOCK.read_text()) != identity():
        raise ValueError("Research sources changed")


def development():
    # V17 updated swap_paper. Do not relabel old events with a new source hash.
    # Read the exact published bytes and demand identical V16 trades and metrics.
    ref = json.loads(v.DEVELOPMENT.read_text())
    sig = ref["identity"]["signals"]
    rows = {}
    for key in ("v11", "raw"):
        path = v.CACHE / (key + "-" + sig[:16] + ".npz")
        if digest(path) != ref["audit"]["files"][key]:
            raise ValueError("Unrecognized market cache")
        rows[key], meta = v.r.cache.load(path, sig)
        if key == "raw":
            ratios = {
                (e.s.symbol, e.s.at): val for e, val in zip(rows[key], meta["ratios"], strict=True)
            }
    return rows, ratios, ref["audit"]


def size(s, px, spec, depth, equity, free, reserved, mult=1):
    terms = sizing(s, px, spec, depth, equity, free, reserved, mult)
    if not terms:
        return None
    qty, lev, mmr, unit = terms
    cap, current = paper.PAPER_TIERS[s.symbol]
    mmr = max(mmr, current)
    cushion = 4 * unit / px
    bound = cushion + (1 + cushion) * (mmr + mult * paper.FEE)
    lev = min(lev, cap, floor(1 / bound))
    if lev < 1 or 1 / lev < bound or qty * px * (1 / lev + mult * paper.FEE) > free + 1e-9:
        return None
    return qty, lev, mmr, unit


class Engine(v.r.policy.Engine):
    sizing = staticmethod(size)


def select(rows, ratios):
    raw = rows["raw"]
    if len(raw) != len(ratios) or not all(map(isfinite, ratios.values())):
        raise ValueError("Unmatched signal ratios")
    return dict(
        v11=rows["v11"],
        v16=[e for e in raw if ratios[e.s.symbol, e.s.at] >= v.p.MULTIPLE],
        v19=[e for e in raw if policy.accepts(e.s, e.quotes[e.lag - 1], e.lag, e.spec["tickSz"])],
    )


def one(events, ratios, a, b, key):
    eligible = v.r.partition(events, a, b, 240)
    idx = {(e.s.symbol, e.s.at): e for e in eligible}
    if len(idx) != len(eligible):
        raise ValueError("Duplicate opportunity")
    scored = [(0, e) for e in eligible]
    for e in eligible:
        v.r.policy.include(e.s, "v11")
        if e.s.at % (3600 if key == "v11" else 900) or not 11 <= e.lag <= 13:
            raise ValueError("Invalid signal clock")
    engine = Engine("v11")
    m, trades = v.r.simulate(scored, "limit", "hold240", 1, attribution=v.r.Costs, engine=engine)
    m.update(v.r.total(trades, m), signals=len(eligible), start=a, end=b)
    for mult, prefix in ((2, "stress"), (3, "triple")):
        other, _ = v.r.simulate(scored, "limit", "hold240", mult, engine=Engine("v11"))
        for field in ("net", "trades", "flags"):
            m[prefix + "_" + field] = other[field]
        m[prefix + "_dd"] = other["drawdown"]
    for t in trades:
        at = t["at"] // 900 * 900
        ident = (t["symbol"], at)
        event = idx[ident]
        if t["at"] != v.r.order(event, "limit", 1)[0] or t["closed"] > min(
            at + 14400, event.calendar - 60
        ):
            raise ValueError("Invalid execution")
        t.update(
            signal=at, entry=engine.positions[ident].entry, cost_r=event.s.features[v.r.policy.COST]
        )
        if key != "v11":
            t["room_multiple"] = ratios[ident]
    panel = dict(metrics=m, records=trades)
    v.audit.verify_panel(panel, a, b)
    return panel


def blocks(pair):
    if pair not in (DEV, TEST):
        raise ValueError("Unregistered period")
    a, b = pair
    step = (b - a) // 3
    return [(t, t + step) for t in range(a, b, step)]


def checkpoint(records):
    reviews = [t for t in records if t["reason"] == CHECKEXIT]
    net = sum(t["net"] for t in reviews)
    return dict(count=len(reviews), net=net, per_entry=net / len(records) if records else None)


def robustness(records, pair):
    a, b = pair
    days = np.zeros((b - a) // DAY)
    symbols = defaultdict(float)
    for t in records:
        if not a <= t["at"] < t["closed"] < b:
            raise ValueError("Wrong period")
        days[(t["at"] - a) // DAY] += t["net"]
        symbols[t["symbol"]] += t["net"]
    boot = np.random.default_rng(19).choice(days, size=(5000, len(days))).sum(axis=1)
    best = max(symbols.values(), default=0)
    return dict(
        batches=len({t["signal"] for t in records}),
        best_symbol=best,
        without_best_symbol=float(days.sum() - best),
        daily=days.tolist(),
        lower=float(np.quantile(boot, 0.05)),
    )


def issues(rows, pair):
    blocks(pair)
    # Reuse the V16 checks and labels, without changing the original frozen study.
    reasons = v.issues(
        dict(v11=rows["v11"], v16=rows["v19"], original=rows["v16"]), v.DEV if pair == DEV else v.TEST
    )
    orig, new = (rows[k]["full"] for k in ("v16", "v19"))
    net = new["metrics"]["net"]
    if not net > orig["metrics"]["net"]:
        reasons.append("Did not beat V16")
    if pair == DEV:
        current, old = (checkpoint(x["records"])["per_entry"] for x in (new, orig))
        if current is None or old is None or current < old:
            reasons.append("Checkpoint loss per entry")
    else:
        robust = robustness(new["records"], pair)
        for ok, name in (
            (robust["batches"] >= 40, "Under 40 signal batches"),
            (robust["without_best_symbol"] > 0, "Concentrated in best symbol"),
            (net > 0 and robust["best_symbol"] <= 0.4 * net, "Symbol concentration"),
            (robust["lower"] > 0, "Nonpositive daily bootstrap lower bound"),
        ):
            if not ok:
                reasons.append(name)
    return reasons


def verify(result, pair):
    check()
    if result["identity"] != identity() or result["period"] != list(pair):
        raise ValueError("Evidence changed")
    if pair == TEST and result["development"] != digest(DEVELOPMENT):
        raise ValueError("Development changed")
    rows = result["results"]
    if set(rows) != {"v11", "v16", "v19"}:
        raise ValueError("Incomplete comparison")
    for row in rows.values():
        v.audit.verify_panel(row["full"], *pair)
        for item, span in zip(row["blocks"], blocks(pair), strict=True):
            v.audit.verify_panel(item, *span)
    if result["issues"] != issues(rows, pair):
        raise ValueError("Wrong decision")


def run(pair):
    path = DEVELOPMENT if pair == DEV else HOLDOUT
    if path.exists():
        raise FileExistsError(path)
    if pair == DEV and not LOCK.exists():
        v.r.write_once(LOCK, identity())
    check()
    if pair == TEST:
        verify(json.loads(DEVELOPMENT.read_text()), DEV)
        rows, ratios, stats = data.build()
    else:
        rows, ratios, stats = development()
    results = {}
    for k, events in select(rows, ratios).items():
        full = one(events, ratios, *pair, k)
        if k == "v16" and pair == DEV:
            prior = json.loads(v.DEVELOPMENT.read_text())["results"]["v16"]["full"]
            if v.run_one(events, ratios, *DEV, "v16") != prior:
                raise ValueError("V16 development reconciliation failed")
            stats["exact_legacy_replay"] = True
            stats["leverage_changes"] = [
                [old["symbol"], old["signal"], old["lev"], new["lev"]]
                for old, new in zip(prior["records"], full["records"], strict=True)
                if old["lev"] != new["lev"]
            ]
            if full["metrics"] != prior["metrics"] or any(
                new["lev"] > old["lev"] or dict(new, lev=old["lev"]) != old
                for old, new in zip(prior["records"], full["records"], strict=True)
            ):
                raise ValueError("Unexpected change under stricter margin")
        parts = [one(events, ratios, *span, k) for span in blocks(pair)]
        results[k] = dict(full=full, blocks=parts)
        print(k, full["metrics"], checkpoint(full["records"]), flush=True)
    result = dict(
        identity=identity(),
        period=list(pair),
        audit=stats,
        results=results,
        issues=issues(results, pair),
    )
    if pair == TEST:
        result["development"] = digest(DEVELOPMENT)
    verify(result, pair)
    v.r.write_once(path, result)
    print(result["issues"])


if __name__ == "__main__":
    run({"dev": DEV, "holdout": TEST}[sys.argv[1]])
