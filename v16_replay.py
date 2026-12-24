"""Locked, read-only V16 strategy comparison on OKX historical data."""

import hashlib, json, sys, time
from concurrent.futures import ProcessPoolExecutor
from math import isfinite
from pathlib import Path
from . import v16_data as data, v16_events as events, v14_replay as r, v14_report as audit
from .v16_data import CACHE, DEV, TEST, OUT, PLAN, digest, p
from .v4_policy import MAX_DD

LOCK = OUT / "OKX-V16-frozen.json"
DEVELOPMENT = OUT / "OKX-V16-development.json"
HOLDOUT = OUT / "OKX-V16-holdout.json"
CONTROL = json.loads(r.DEV.read_text())["results"]["v11"][-1]


def module(name):
    return digest(Path(__file__).with_name(name + ".py"))


def source():
    return hashlib.sha256(
        (
            r.cache.signature()
            + "".join(module(x) for x in ("v16_data", "v16_events", "v16_policy", "v15_data"))
        ).encode()
    ).hexdigest()


def identity():
    data.verify()
    r.check()
    return dict(
        plan=PLAN,
        signals=source(),
        replay=module("v16_replay"),
        audit=module("v14_report"),
        base=r.identity(),
        control=digest(r.DEV),
    )


def check():
    if json.loads(LOCK.read_text()) != identity():
        raise ValueError("Different frozen protocol or sources")


def development_events():
    sig = source()
    paths = {k: CACHE / (k + "-" + sig[:16] + ".npz") for k in ("v11", "raw")}
    if not all(path.exists() for path in paths.values()):
        rows, ratios, stats = events.build(DEV)
        CACHE.mkdir(exist_ok=True)
        for k, path in paths.items():
            r.cache.save(
                path,
                rows[k],
                dict(stats=stats, ratios=[ratios.get((e.s.symbol, e.s.at)) for e in rows[k]]),
                sig,
            )
    rows = {}
    audits = {}
    for k, path in paths.items():
        rows[k], audits[k] = r.cache.load(path, sig)
    if audits["v11"]["stats"] != audits["raw"]["stats"]:
        raise ValueError("Mismatched development panels")
    ratios = {
        (e.s.symbol, e.s.at): ratio for e, ratio in zip(rows["raw"], audits["raw"]["ratios"], strict=True)
    }
    if len(ratios) != len(rows["raw"]) or not all(isfinite(x) for x in ratios.values()):
        raise ValueError("Invalid selection inputs")
    rows["v16"] = [e for e in rows["raw"] if ratios[e.s.symbol, e.s.at] >= p.MULTIPLE]
    return (
        rows,
        ratios,
        dict(audits["raw"]["stats"], files={k: digest(path) for k, path in paths.items()}),
    )


def parts(pair):
    if pair not in (DEV, TEST):
        raise ValueError("Unexpected evaluation interval")
    a, b = pair
    delta = (b - a) // 3
    return [(t, t + delta) for t in range(a, b, delta)]


def run_one(rows, ratios, a, b, k):
    eligible = r.partition(rows, a, b, 240)
    if len({(e.s.symbol, e.s.at) for e in eligible}) != len(eligible):
        raise ValueError("Duplicate event")
    for e in eligible:
        r.policy.include(e.s, "v11")
        if e.s.at % 900 or not 11 <= e.lag <= 13 or not a <= e.s.at < b:
            raise ValueError("Incorrect clock")
        if k == "v16" and not ratios[e.s.symbol, e.s.at] >= p.MULTIPLE:
            raise ValueError("Cost screen bypass")
    if k == "v11":
        result = r.one(eligible, a, b, "v11")
    else:
        scores = [(0, e) for e in eligible]
        engine = r.policy.Engine("v11")
        m, ts = r.simulate(scores, "limit", "hold240", 1, attribution=r.Costs, engine=engine)
        m.update(r.total(ts, m), signals=len(eligible), start=a, end=b)
        for mult, prefix in ((2, "stress"), (3, "triple")):
            other, _ = r.simulate(scores, "limit", "hold240", mult, engine=r.policy.Engine("v11"))
            for field in ("net", "trades", "flags"):
                m[prefix + "_" + field] = other[field]
            m[prefix + "_dd"] = other["drawdown"]
        lookup = {(e.s.symbol, e.s.at): e for e in eligible}
        if len(engine.positions) != len(ts):
            raise ValueError("Unmatched fill")
        for t in ts:
            at = t["at"] // 900 * 900
            key = t["symbol"], at
            e = lookup[key]
            pos = engine.positions[key]
            if t["at"] != r.order(e, "limit", 1)[0] or t["closed"] > min(at + 14400, e.calendar - 60):
                raise ValueError("Fill or exit mismatch")
            t.update(
                signal=at, entry=pos.entry, room_multiple=ratios[key], cost_r=e.s.features[r.policy.COST]
            )
        result = dict(metrics=m, records=ts)
    audit.verify_panel(result, a, b)
    return result


def evaluate(job):
    k, rows, ratios, pair = job
    full = run_one(rows, ratios, *pair, k)
    blocks = [run_one(rows, ratios, a, b, k) for a, b in parts(pair)]
    return dict(full=full, blocks=blocks)


def efficiency(m):
    drag = m["gross"] - m["net"]
    return m["gross"] / drag if drag > 0 and isfinite(drag) else None


def issues(rows, pair):
    out = []
    base, c = [rows[x]["full"]["metrics"] for x in ("v11", "v16")]
    if pair == DEV:
        out.extend(r.dev_issues(dict(v11=rows["v11"]["blocks"], combined=rows["v16"]["blocks"])))
    elif pair == TEST:
        s = r.summarize(rows["v16"]["full"]["records"])
        checks = [
            (s["without_best_day"] > 0, "Nonpositive without best day"),
            (
                sum(x["metrics"]["net"] > 0 for x in rows["v16"]["blocks"]) >= 2,
                "Fewer than two profitable subperiods",
            ),
            (s["trades"] >= 300, "Under 300 out-of-sample fills"),
            ((s["rate"] or 0) >= 0.50, "Win rate under 50% or unavailable"),
            ((s["pf"] or 0) > 1.3, "PF at most 1.3 or unavailable"),
            ((s["payoff"] or 0) >= 1.5, "Payoff below 1.5 or unavailable"),
        ]
        out.extend(reason for ok, reason in checks if not ok)
    else:
        raise ValueError("Unknown evaluation period")
    for k in ("gross", "net", "stress_net"):
        if not c[k] > 0:
            out.append("Nonpositive " + k)
    if not c["net"] > base["net"]:
        out.append("Did not beat V11")
    x, y = efficiency(c), efficiency(base)
    if x is None or y is None or not x > y:
        out.append("No verified improvement in gross per unit cost")
    for item in rows.values():
        for block in [item["full"], *item["blocks"]]:
            m = block["metrics"]
            if not r.v8_gate.clean(m) or m["triple_flags"] or not 0 <= m["triple_dd"] < MAX_DD:
                out.append("Risk or data failure")
    return list(dict.fromkeys(out))


def verify(result, pair):
    check()
    rows = result["results"]
    if result["identity"] != identity() or set(rows) != (
        {"v11", "v16", "raw"} if pair == DEV else {"v11", "v16"}
    ):
        raise ValueError("Unexpected comparison")
    for item in rows.values():
        audit.verify_panel(item["full"], *pair)
        for block, span in zip(item["blocks"], parts(pair), strict=True):
            audit.verify_panel(block, *span)
    if pair == DEV:
        baseline = rows["v11"]["full"]
        if any(CONTROL[k] != baseline[k] for k in ("metrics", "records")):
            raise ValueError("V11 control diverged")
    elif result["development"] != digest(DEVELOPMENT) or result["archive"] != digest(data.MANIFEST):
        raise ValueError("Holdout provenance failure")
    if result["issues"] != issues(rows, pair):
        raise ValueError("Invalid verdict")


def run(pair):
    start = time.monotonic()
    path = DEVELOPMENT if pair == DEV else HOLDOUT
    if path.exists():
        raise FileExistsError(path)
    if pair == DEV and not LOCK.exists():
        r.write_once(LOCK, identity())
    check()
    if pair == TEST:
        verify(json.loads(DEVELOPMENT.read_text()), DEV)
        rows, ratios, stats = events.build(TEST)
    else:
        rows, ratios, stats = development_events()
    setup = time.monotonic() - start
    jobs = [(k, v, ratios, pair) for k, v in rows.items()]
    # Share the original signals across portfolios, without copying quote matrices to workers.
    if pair == DEV:
        with ProcessPoolExecutor(2) as pool:
            futures = {k: pool.submit(worker, k) for k in ("v16", "raw")}
            results = {"v11": evaluate(jobs[0])}
            results.update({k: f.result() for k, f in futures.items()})
    else:
        results = {j[0]: evaluate(j) for j in jobs}
    result = dict(
        identity=identity(),
        audit=stats,
        results=results,
        issues=issues(results, pair),
        setup_seconds=setup,
        seconds=time.monotonic() - start,
    )
    if pair == TEST:
        result.update(development=digest(DEVELOPMENT), archive=digest(data.MANIFEST))
    verify(result, pair)
    r.write_once(path, result)
    print(stats, result["issues"], result["seconds"])
    for k, res in results.items():
        print(k, res["full"]["metrics"], [round(x["metrics"]["net"], 3) for x in res["blocks"]])


def worker(k):
    check()
    rows, ratios, _ = development_events()
    return evaluate((k, rows[k], ratios, DEV))


if __name__ == "__main__":
    run({"dev": DEV, "check": TEST}[sys.argv[1]])
