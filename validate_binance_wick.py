"""Offline BTC 10m wick-rejection study (2020-2026). Research only.

Protocol: output/Binance-Wick-protocol.md.  No live DB or network calls.
"""

from __future__ import annotations

import argparse
import json
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import binance_reversal as rev
from . import binance_v22 as v22
from .binance_events import read_archives  # noqa: F401  (documented data family)
from .binance_wave import indicators, us_open
from .binance_direction import spot_features
from .validate_binance_v22 import monthly, timestamp

ROOT = Path(__file__).parent
OUT = ROOT / "output"
DATA = Path.home() / "Library/Application Support/BTCSignal/data"
V21 = DATA / "binance-v21-20261227"
WICK = DATA / "binance-wick-20261228"
VERSION = "wick-study-1"
DAY = 86400
GAP = 1800


def label_files():
    """(label, left, right, root) for 2020-01..2026-12-25."""
    out = []
    for year in range(2020, 2027):
        if year == 2026:
            months = range(1, 12)
        else:
            months = range(1, 13)
        for month in months:
            label = f"{year}-{month:02d}"
            root = V21 / "older" if year <= 2021 else (V21 if year <= 2024 else WICK)
            left = timestamp(label + "-01")
            right = timestamp(f"{year + (month == 12)}-{month % 12 + 1:02d}-01")
            out.append((label, left, right, root))
    for day in range(1, 26):
        label = f"2026-12-{day:02d}"
        left = timestamp(label)
        out.append((label, left, left + 86400, WICK))
    return out


def wick_features(rows):
    """Last closed 1m bar + 5m/15m aggregates; all bars end at decision time."""
    last = rows[-1]
    o, h, l, c = last[1], last[2], last[3], last[4]
    rng = h - l
    upper = h - max(o, c)
    lower = min(o, c) - l
    body = c - o
    out = dict(
        u1=upper / rng if rng > 0 else 0.0,
        l1=lower / rng if rng > 0 else 0.0,
        body1=body / rng if rng > 0 else 0.0,
        bar_pos=(c - l) / rng if rng > 0 else 0.5,
        ret5=c / rows[-6][4] - 1.0 if len(rows) >= 6 and rows[-6][4] else 0.0,
        ret15=c / rows[-16][4] - 1.0 if len(rows) >= 16 and rows[-16][4] else 0.0,
        ret30=c / rows[-31][4] - 1.0 if len(rows) >= 31 and rows[-31][4] else 0.0,
    )
    for k, name in ((5, "5"), (15, "15")):
        seg = rows[-k:]
        oo, cc = seg[0][1], seg[-1][4]
        hh = max(r[2] for r in seg)
        ll = min(r[3] for r in seg)
        rr = hh - ll
        out[f"u{name}"] = (hh - max(oo, cc)) / rr if rr > 0 else 0.0
        out[f"l{name}"] = (min(oo, cc) - ll) / rr if rr > 0 else 0.0
    return out


def load_rows(log=print):
    """All 900s slots; extremes carry V22 key/base, all slots carry wick/hit."""
    rows = []
    spot = {}
    cov = Counter()
    t0 = time.time()
    for label, left, right, root in label_files():
        spot_now = {}
        index = {}
        for t, row in monthly([root], "spot", label, cov):
            if not left <= t < right:
                raise ValueError(f"misfiled spot {label} {t}")
            spot[t] = row
            spot_now[t] = row
        for t, p in monthly([root], "index", label, cov):
            if not left <= t < right:
                raise ValueError(f"misfiled index {label} {t}")
            index[t] = p
        if not index:
            spot = {k: v for k, v in spot.items() if k >= right - 241 * 60}
            continue
        stop = min(right - 600, max(index) - 600 + 1)
        for t in range(left, stop, 900):
            if us_open(t):
                continue
            cov["slots"] += 1
            a = t - 60
            if any(k not in spot for k in range(a - 240 * 60, a, 60)):
                cov["missing_spot"] += 1
                continue
            if any(k not in index for k in range(t, t + 601, 60)):
                cov["missing_index"] += 1
                continue
            if index[t] == index[t + 600]:
                cov["ties"] += 1
                continue
            bars = [spot[k] for k in range(a - 240 * 60, a, 60)]
            raw = spot_features(bars)
            side = rev.extreme(raw["location"]) if raw else None
            hit_up = int(index[t + 600] > index[t])
            w = wick_features(bars)
            if side:
                f = indicators(bars)
                if f["asof"] != a:
                    raise ValueError("bar alignment")
                atr = f["atr"] or 0.0
                rng = bars[-1][2] - bars[-1][3]
                if atr > 0:
                    w["u_atr"] = w["u1"] * rng / atr
                    w["l_atr"] = w["l1"] * rng / atr
                key, reason = rev.classify(f, side)
                hit = hit_up if side == "up" else 1 - hit_up
                rows.append(
                    dict(
                        t=t,
                        side=side,
                        hit=hit,
                        hit_up=hit_up,
                        key=key,
                        base=reason is None,
                        reason=reason,
                        loc=float(raw["location"]),
                        atr=float(f["atr"] or 0.0),
                        **w,
                    )
                )
            else:
                rows.append(
                    dict(
                        t=t,
                        side=None,
                        hit=None,
                        hit_up=hit_up,
                        key=None,
                        base=False,
                        reason=None,
                        loc=float(raw["location"]) if raw else 0.5,
                        atr=0.0,
                        **w,
                    )
                )
        spot = {k: v for k, v in spot.items() if k >= right - 241 * 60}
        if len(rows) % 20000 < 500:
            log(f"{label} rows={len(rows)} elapsed={time.time()-t0:.1f}s")
    return rows, dict(cov)


def quarter_start(t):
    m = datetime.fromtimestamp(int(t), timezone.utc)
    return int(datetime(m.year, ((m.month - 1) // 3) * 3 + 1, 1, tzinfo=timezone.utc).timestamp())


def quarters(first, stop):
    edges = [timestamp(f"{y}-{m:02d}-01") for y in range(first, stop) for m in (1, 4, 7, 10)] + [
        timestamp(f"{stop}-01-01")
    ]
    return list(zip(edges, edges[1:]))


def v22_entries(rows, first, stop):
    """Quarter-frozen V22 baseline on the same extreme rows."""
    ordered = [r for r in rows if r["side"] is not None]
    entries = []
    for q, qend in quarters(first, stop):
        left = q - 365 * DAY
        cutoff = q - GAP
        groups = defaultdict(lambda: [0, 0])
        for r in ordered:
            if left <= r["t"] and r["t"] + 600 < cutoff:
                groups[r["key"]][0] += r["hit"]
                groups[r["key"]][1] += 1
        for r in ordered:
            if not (q <= r["t"] < qend - 600) or not r["base"]:
                continue
            h, n = groups.get(r["key"], (0, 0))
            if n >= v22.MIN_SAMPLES and (h + 10) / (n + 20) >= v22.THRESHOLD:
                entries.append(r)
    return entries


def sim(entries):
    m = v22.metrics([r["hit"] for r in entries])
    qnets = []
    for q, qend in quarters(2020, 2027):
        hs = [r["hit"] for r in entries if q <= r["t"] < qend]
        qnets.append(v22.metrics(hs)["net"] if hs else 0.0)
    return dict(m, quarters_positive=sum(x > 0 for x in qnets), qnets=[round(x, 2) for x in qnets])


def signal_wick(r, kind):
    """Return True when the closed-candle wick supports the extreme side."""
    if r["side"] is None:
        return False
    up = r["side"] == "up"
    if kind == "W1_40":
        return (r["l1"] if up else r["u1"]) >= 0.40
    if kind == "W1_50":
        return (r["l1"] if up else r["u1"]) >= 0.50
    if kind == "W1_60":
        return (r["l1"] if up else r["u1"]) >= 0.60
    if kind == "W1_50_body":
        return (r["l1"] if up else r["u1"]) >= 0.50 and ((r["bar_pos"] >= 0.5) if up else (r["bar_pos"] <= 0.5))
    if kind == "W1_50_trend":
        return (r["l1"] if up else r["u1"]) >= 0.50 and ((r["ret15"] < 0) if up else (r["ret15"] > 0))
    if kind == "W5_50":
        return (r["l5"] if up else r["u5"]) >= 0.50
    if kind == "W15_50":
        return (r["l15"] if up else r["u15"]) >= 0.50
    wick = r["l1"] if up else r["u1"]
    if kind == "W1_ATR_05":
        return (r.get("l_atr", 0.0) if up else r.get("u_atr", 0.0)) >= 0.5
    if kind == "W1_ATR_10":
        return (r.get("l_atr", 0.0) if up else r.get("u_atr", 0.0)) >= 1.0
    if kind == "W1_wick_body":
        return wick >= 0.40 and wick >= abs(r["body1"])
    raise ValueError(kind)


WICK_KINDS = ("W1_40", "W1_50", "W1_60", "W1_50_body", "W1_50_trend", "W5_50", "W15_50")
EXTRA_KINDS = ("W1_ATR_05", "W1_ATR_10", "W1_wick_body")


def all_wick_entries(rows):
    out = []
    for r in rows:
        if r["l1"] >= 0.50 and r["ret15"] < 0:
            out.append(dict(r, side="up", hit=r["hit_up"]))
        elif r["u1"] >= 0.50 and r["ret15"] > 0:
            out.append(dict(r, side="down", hit=1 - r["hit_up"]))
    return out


def period_metrics(rows, first, stop, v22_base, all_wick):
    out = {"v22": sim(v22_base), "all_wick_50": sim(all_wick)}
    for kind in WICK_KINDS:
        chosen = [r for r in rows if r["side"] is not None and signal_wick(r, kind)]
        out[kind] = sim(chosen)
        for side in ("up", "down"):
            out[f"{kind}_{side}"] = sim([r for r in chosen if r["side"] == side])
    for kind in EXTRA_KINDS:
        out[kind] = sim([r for r in rows if r["side"] is not None and signal_wick(r, kind)])
    for kind in ("W1_50", "W5_50"):
        taken = [r for r in v22_base if signal_wick(r, kind)]
        out[f"V22+{kind}"] = sim(taken)
    return out


def compare(base, cand):
    strict = (
        cand["samples"] > 0
        and base["accuracy"] is not None
        and cand["accuracy"] is not None
        and cand["accuracy"] > base["accuracy"]
        and cand["net"] >= base["net"]
        and cand["loss"] <= base["loss"]
        and cand["drawdown"] <= base["drawdown"]
        and cand["stress"] > 0
        and cand["quarters_positive"] >= 2
    )
    return strict


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUT / "Binance-Wick-study.json")
    args = parser.parse_args(argv)
    rows, coverage = load_rows()
    print("rows", len(rows), "coverage", coverage, flush=True)
    periods = {}
    for name, first, stop in (
        ("2021", 2021, 2022),
        ("2023-24", 2023, 2025),
        ("2025", 2025, 2026),
        ("2026-final", 2026, 2027),
    ):
        base = v22_entries(rows, first, stop)
        start_ts = timestamp(f"{first}-01-01")
        stop_ts = timestamp("2027-01-01") if stop > 2026 else timestamp(f"{stop}-01-01")
        plist = [r for r in rows if start_ts <= r["t"] < stop_ts]
        allw = all_wick_entries(plist)
        out = period_metrics(plist, first, stop, base, allw)
        periods[name] = dict(period=[first, stop], metrics=out)
        print(name, "v22", base and sim(base)["samples"], "all", len(plist), flush=True)
        for key in ("v22", "all_wick_50", *WICK_KINDS, *EXTRA_KINDS, "V22+W1_50", "V22+W5_50"):
            m = out[key]
            print(f"  {key:12} n={m['samples']:4} hit={m['hits']:4} acc={(m['accuracy'] or 0)*100:6.2f}% net={m['net']:+7.2f} loss={m['loss']:6.2f} dd={m['drawdown']:5.2f} stress={m['stress']:+6.2f} q+={m['quarters_positive']}")
        for kind in ("W1_50", "W5_50"):
            ok = compare(out["v22"], out[f"V22+{kind}"])
            periods[name][f"V22+{kind}_passed"] = ok
            print(f"  V22+{kind} strict gates: {ok}")
        for kind in ("W1_40", "W1_50", "W1_60", "W5_50"):
            print(
                f"  {kind} side: up n={out[kind+'_up']['samples']} acc={(out[kind+'_up']['accuracy'] or 0)*100:.2f}% "
                f"net={out[kind+'_up']['net']:+.2f}; down n={out[kind+'_down']['samples']} "
                f"acc={(out[kind+'_down']['accuracy'] or 0)*100:.2f}% net={out[kind+'_down']['net']:+.2f}"
            )
    # Decide: both 2023-24/2025/2021 and 2026-final for incremental filters; pure wick
    # requires its own per-period thresholds.
    verdict = {}
    for kind in ("W1_50", "W5_50"):
        passed = all(
            periods[name].get(f"V22+{kind}_passed") is True
            and periods[name]["metrics"]["V22+{}".format(kind)]["samples"] >= (20 if name == "2026-final" else 1)
            for name in ("2021", "2023-24", "2025", "2026-final")
        )
        verdict[f"V22+{kind}"] = passed
    for kind in WICK_KINDS:
        passed = True
        for name in ("2021", "2023-24", "2025", "2026-final"):
            m = periods[name]["metrics"][kind]
            b = periods[name]["metrics"]["v22"]
            if not (
                m["samples"] >= 200
                and m["accuracy"] is not None
                and m["accuracy"] > v22.BREAKEVEN
                and m["net"] > 0
                and m["stress"] > 0
                and m["quarters_positive"] >= 2
                and b["accuracy"] is not None
                and m["accuracy"] >= b["accuracy"]
                and m["loss"] <= b["loss"]
                and m["drawdown"] <= b["drawdown"]
            ):
                passed = False
        verdict[kind] = passed
    result = dict(
        version=VERSION,
        protocol="output/Binance-Wick-protocol.md",
        coverage=coverage,
        rows=len(rows),
        periods=periods,
        verdict=verdict,
        passed=any(verdict.values()),
    )
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print("verdict", verdict, "passed", result["passed"])


if __name__ == "__main__":
    main()
