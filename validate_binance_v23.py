"""Replay one frozen BTC candidate and the actual quarterly V22 bar rule.

One input file per UTC month or day, plus the end of the preceding file for
feature warm-up. No imputed half-minute prices. Future opens are only for labels.
"""

from __future__ import annotations
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import NamedTuple

from . import binance_reversal as rev, binance_v21 as scoring, binance_v22 as old, binance_v23 as new
from .binance_wave import indicators, us_open
from .validate_binance_v22 import DAY, GAP, monthly, quarters, timestamp


class Label(NamedTuple):
    t: int
    key: str
    base: bool
    candidate: str | None
    hit: int | None


def periods():
    return [f"{y}-{m:02d}" for y in range(2020, 2027) for m in range(1, 13) if (y, m) < (2026, 12)] + [
        f"2026-12-{d:02d}" for d in range(1, 27)
    ]


def targets(rows, index, begin, stop, counts):
    """Prefilter only mathematically necessary conditions off the scoring grid."""
    import numpy as np
    from numpy.lib.stride_tricks import sliding_window_view

    if len(rows) < 240:
        return
    x = np.asarray(rows, dtype=float)
    # Last eligible candle ends at t-60. Its open timestamp is t-120.
    t = x[:, 0].astype("int64") + 120
    close = x[29:, 4]
    lo = sliding_window_view(x[:, 3], 30).min(1)
    hi = sliding_window_view(x[:, 2], 30).max(1)
    loc = np.divide(close - lo, hi - lo, out=np.full_like(close, 0.5), where=hi > lo)
    direction = np.where(loc <= rev.LOW_ZONE, 1, np.where(loc >= rev.HIGH_ZONE, -1, 0))
    keep = (t[29:] >= begin) & (t[29:] < stop) & (direction != 0)
    keep &= (t[29:] % 900 == 0) | ((2 * x[29:, 7] - x[29:, 6]) * direction > 0)
    for j in np.flatnonzero(keep):
        i = int(j) + 29
        start = int(t[i])
        if i < 239 or rows[i - 239][0] != start - 241 * 60 or us_open(start):
            continue
        hist = rows[i - 239 : i + 1]
        if not sum(r[6] for r in hist[-30:]):
            continue
        f = indicators(hist)
        assert f["asof"] == start - 60
        side = rev.extreme(f["loc"])
        key, reason = rev.classify(f, side)
        candidate, _ = new.classify(f, side)
        if start % 900 and not candidate:
            continue
        # Keep a timestamp even if the outcome is absent. Dedup precedes scoring.
        hit = None
        if any(k not in index for k in range(start, start + 601, 60)):
            counts["missing_index"] += 1
        elif index[start] == index[start + 600]:
            counts["tie"] += 1
        else:
            hit = int((index[start + 600] > index[start]) == (side == "up"))
        yield Label(start, key, reason is None, candidate, hit)


def part(job):
    roots, label, prev, following, begin, end = job
    counts = Counter()
    rows = []
    if prev:
        rows = [r for t, r in monthly(roots, "spot", prev, Counter()) if t >= begin - 241 * 60]
    for t, r in monthly(roots, "spot", label, counts):
        if not begin <= t < end or (rows and rows[-1][0] >= t):
            raise ValueError(f"spot {label} misaligned at {t}")
        rows.append(r)
    index = {}
    for t, p in monthly(roots, "index", label, counts):
        if not begin <= t < end or t in index:
            raise ValueError(f"index {label} misaligned at {t}")
        index[t] = p
    counts.update(spot_minutes=sum(r[0] >= begin for r in rows), index_minutes=len(index))
    # Minute-level training can cross a month/day boundary. Only read the
    # required opens from the next verified file, never future spot features.
    if following:
        for t, p in monthly(roots, "index", following, Counter()):
            if t >= end + 600:
                break
            if t < end or t in index:
                raise ValueError(f"index {following} misaligned at {t}")
            index[t] = p
    return label, list(targets(rows, index, begin, end, counts)), dict(counts)


def train(rows, quarter):
    low = quarter - 365 * DAY
    cutoff = quarter - GAP
    v22, v23 = defaultdict(lambda: [0, 0]), defaultdict(lambda: [0, 0])
    free = low
    for row in rows:
        if row.t < low or row.t + 600 >= cutoff:
            continue
        if not row.t % 900 and row.hit is not None:
            v22[row.key][0] += row.hit
            v22[row.key][1] += 1
        if row.candidate and row.t >= free:
            free = row.t + 600
            if row.hit is not None:
                v23[row.candidate][0] += row.hit
                v23[row.candidate][1] += 1
    return dict(v22), dict(v23)


def audit(rows, first, stop, begin=None, until=None):
    counts = Counter()
    base = []
    trial = []
    pairs = []
    folds = []
    cohorts = defaultdict(list)
    # Attribution only. These groups are not additional candidates or acceptance gates.
    outcomes = defaultdict(list)
    by_year = defaultdict(lambda: [[], []])
    for q, end in quarters(first, stop):
        start = max(q, begin or q)
        finish = min(end, until or end)
        if start >= finish:
            continue
        oldgroups, groups = train(rows, q)
        a = []
        b = []
        for row in rows:
            if row.t % 900 or not start <= row.t < finish - 600 or row.hit is None:
                continue
            if not row.base and not row.candidate:
                continue
            p, _ = rev.estimate(*oldgroups.get(row.key, (0, 0))) if row.base else (None, None)
            accepted = p is not None and p >= old.THRESHOLD
            if accepted:
                a.append(row.hit)
            if row.base:
                outcomes["original_confirmation"].append(row.hit)
            if not row.candidate:
                if accepted:
                    outcomes["removed"].append(row.hit)
                continue
            prob, _, why = new.estimate(groups, row.candidate)
            if not row.base:
                outcomes["recovery_only"].append(row.hit)
            if accepted and why:
                outcomes["removed"].append(row.hit)
            elif accepted:
                outcomes["retained"].append(row.hit)
            elif not why:
                outcomes["added"].append(row.hit)
            if p is not None and prob is not None:
                pairs.append(((row.hit - p) ** 2, (row.hit - prob) ** 2))
            counts["confirmed"] += 1
            if why:
                counts[why] += 1
            else:
                b.append(row.hit)
                cohorts[row.candidate].append(row.hit)
        base.extend(a)
        trial.extend(b)
        year = datetime.fromtimestamp(q, timezone.utc).year
        by_year[year][0].extend(a)
        by_year[year][1].extend(b)
        folds.append(
            dict(
                start=start,
                end=finish,
                v22=scoring.metrics(a),
                v23=scoring.metrics(b),
                n22=sum(x[1] for x in oldgroups.values()),
                n23=sum(x[1] for x in groups.values()),
            )
        )
    oldm, newm = scoring.metrics(base), scoring.metrics(trial)
    gates = scoring.compare(oldm, newm)
    gates["quarters"] = sum(f["v23"]["net"] > 0 for f in folds) >= 2
    return dict(
        v22=oldm,
        v23=newm,
        details=dict(counts),
        checks=gates,
        passed=all(gates.values()),
        brier_pairs=len(pairs),
        brier=[sum(x) / len(x) for x in zip(*pairs)] or [None, None],
        groups={k: scoring.metrics(v) for k, v in cohorts.items()},
        attribution={
            k: scoring.metrics(outcomes[k])
            for k in ("original_confirmation", "recovery_only", "removed", "retained", "added")
        },
        years={k: dict(v22=scoring.metrics(a), v23=scoring.metrics(b)) for k, (a, b) in by_year.items()},
        folds=folds,
    )


def run(roots, output, workers=3):
    names = periods()
    times = [timestamp(k if len(k) > 7 else k + "-01") for k in names] + [timestamp("2026-12-27")]
    jobs = [
        (
            roots,
            k,
            names[i - 1] if i else None,
            names[i + 1] if i + 1 < len(names) else None,
            times[i],
            times[i + 1],
        )
        for i, k in enumerate(names)
    ]
    rows = []
    coverage = Counter()
    day = None
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for k, batch, counts in pool.map(part, jobs):
            if k == "2026-12-26":
                day = counts
            else:
                coverage.update(counts)
            rows.extend(batch)
            print(k, len(batch), len(rows), flush=True)
    assert all(a.t < b.t for a, b in zip(rows, rows[1:]))
    # The 2022 warm-up in the V22 reference starts with no December carry-in.
    main = [r for r in rows if r.t >= timestamp("2022-01-01") + 241 * 60]
    periods_out = dict(
        replication=audit(rows, 2021, 2022),
        main=audit(main, 2023, 2025),
        recent=audit(rows, 2025, 2027, until=timestamp("2026-12-26")),
    )
    for k in ("main", "replication"):
        original = json.loads(
            (
                Path(__file__).parent / "output" / f"Binance-V22-{('audit' if k=='main' else k)}.json"
            ).read_text()
        )["arms"]["v22_primary"]
        for field in ("samples", "hits", "net", "loss", "drawdown", "stress"):
            if periods_out[k]["v22"][field] != original[field]:
                raise ValueError((k, field, periods_out[k]["v22"], original))
    fresh = audit(rows, 2026, 2027, begin=timestamp("2026-12-26"), until=timestamp("2026-12-27"))
    out = dict(
        version=new.VERSION,
        coverage=dict(coverage),
        periods=periods_out,
        archive_check=fresh,
        archive_coverage=day,
        passed=all(x["passed"] for x in periods_out.values()),
    )
    output.mkdir(exist_ok=True, parents=True)
    (output / "Binance-V23-audit.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    )
    q = timestamp("2026-10-01")
    cal = dict(version=new.VERSION, quarter=q, groups=train(rows, q)[1], cutoff=q - GAP)
    (output / "binance_v23.json").write_text(json.dumps(cal, indent=2, sort_keys=True) + "\n")
    for k, v in {**periods_out, "archive_check": fresh}.items():
        print(k, v["v22"], v["v23"], v["details"], v["brier"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("roots", nargs="+", type=Path)
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    run(args.roots, args.output, args.workers)
