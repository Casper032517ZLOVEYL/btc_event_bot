"""Incremental development-only replay for future entry changes.

An entry rule can only select a subset of the original signals. Equal subsets
share an execution result when the data, engine, exit and time block agree.
No path to the independent archive or simulated wallet is exposed here.
"""

import hashlib, json, time
from concurrent.futures import ProcessPoolExecutor
from . import v15_replay as v
from .v14_benchmark import read_result
from .v3_history import store

ROOT = v.data.CACHE / "development"


def key(period, engine, archive, chosen):
    if period not in v.r.PERIODS or engine not in ("v11", "fixed60"):
        raise ValueError("Development only")
    selection = [(e.s.at, e.s.symbol) for e in chosen]
    if len(set(selection)) != len(selection) or any(not period[0] <= t < period[1] for t, _ in selection):
        raise ValueError("Invalid signal list")
    token = (v.r.identity(), period, engine, archive, selection)
    return hashlib.sha256(json.dumps(token, sort_keys=True).encode()).hexdigest()


def work(period):
    if period not in v.r.PERIODS:
        raise ValueError("Development only")
    events, _, archive = v.r.cache.panel(*period)
    selected = [e for e in events if v.confirmed(e.s)]
    jobs = {}
    for engine, case in (("v11", "confirmed30"), ("fixed60", "combined")):
        token = key(period, engine, archive, selected)
        path = ROOT / (token + ".json")
        result = read_result(path, token)
        hit = result is not None
        if not hit:
            result = v.r.one(selected, *period, engine)
            if key(period, engine, archive, selected) != token:
                raise RuntimeError("Engine changed during replay")
            v.audit.verify_panel(result, *period)
            raw = json.dumps(result, sort_keys=True, allow_nan=False).encode()
            store(path, dict(key=token, result=result, sha=hashlib.sha256(raw).hexdigest()))
        v.audit.verify_panel(result, *period)
        jobs[case] = (dict(result, cache=archive), hit)
    return jobs


def main():
    ROOT.mkdir(exist_ok=True, parents=True)
    start = time.monotonic()
    periods = v.r.PERIODS
    if not any(ROOT.glob("*.json")):
        with ProcessPoolExecutor(len(periods)) as pool:
            panels = list(pool.map(work, periods))
    else:
        panels = list(map(work, periods))
    match = False
    # Check exact equality with locked results whenever the original filter is active.
    if v.DEV.exists() and json.loads(v.LOCK.read_text()) == v.identity():
        frozen = json.loads(v.DEV.read_text())
        v.verify_dev(frozen)
        for i, panel in enumerate(panels):
            for case, (result, _) in panel.items():
                if result != frozen["results"][case][i]:
                    raise ValueError("Incremental replay differs from locked run")
        match = True
    for case in panels[0]:
        stats = [p[case][0]["metrics"] for p in panels]
        print(
            f"{case} | {sum(x['trades'] for x in stats)} fills | {sum(x['net'] for x in stats):+.3f} USDT"
        )
    hits = sum(hit for panel in panels for _, hit in panel.values())
    print(
        f"Development only | reused {hits}/{len(panels)*2} | match to frozen run {match} | {time.monotonic()-start:.3f}s"
    )


if __name__ == "__main__":
    main()
