"""Frozen pullback forecast, 1m execution and paired entry diagnostics."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import argparse, hashlib, json
from pathlib import Path
from .v32_data import BATCHES, LAST, DAY, CACHE, setups
from .v32_policy import FIELDS, TARGET, limit, crossed, expected_net, model_id, calibration_issue
from .v3_history import ROOT, store
from .v3_policy import adverse, size_for, Position, RiskLimits, accept, Signal
from .v3_study import split
from .v31_study import fit
from .swap_paper import CAPITAL, FEE, TIERS

PLAN = "80895fc2cbc05c9e0f708478a8ff47a5180fabc94dacd8f1f7ab986ef94c722f"


@dataclass
class Sample:
    s: Signal
    spec: dict
    bars: list
    outcomes: dict


def load(end, days, *, source=None, stop=None):
    cutoff = stop if stop is not None else end + (57600 if end == LAST else 0)
    pages = defaultdict(dict)
    for f in CACHE.glob("*.json"):
        sym, page_end = f.stem.split("-")
        if end - days * DAY < int(page_end) <= cutoff:
            for k, v in json.loads(f.read_text()).items():
                t = int(k)
                if t != v[0] or (t in pages[sym] and pages[sym][t] != v):
                    raise ValueError("Inconsistent cached minute")
                pages[sym][t] = v
    items = []
    missing = conflicts = 0
    for s, spec, five in source if source is not None else setups(end, days):
        bars = [pages[s.symbol].get(s.at + i * 60) for i in range(30)]
        if None in bars:
            missing += 1
            continue
        for i, b in enumerate(five):
            group = bars[5 * i : 5 * i + 5]
            agg = [group[0][1], max(x[2] for x in group), min(x[3] for x in group), group[-1][4]]
            if any(abs(a - z) > spec["tickSz"] * 0.01 for a, z in zip(agg, b[1:5])):
                conflicts += 1
                break
        else:
            items.append(Sample(s, spec, bars, {}))
    return sorted(items, key=lambda e: (e.s.at, e.s.symbol)), missing, conflicts


def entry(e, mult=1, immediate=False):
    s = e.s
    tick = e.spec["tickSz"]
    _, o, h, l, c, v = e.bars[0]
    if v <= 0:
        return "zero_volume"
    if immediate:
        px = adverse(o + s.side * tick, s.side, tick, mult)
        return px if abs(px - s.anchor) <= s.distance * 0.25 else "gap"
    best = l if s.side == 1 else h
    if not crossed(s, best + s.side * tick, tick, mult):
        return "touch" if (best - limit(s, tick)) * s.side <= 0 else "unreached"
    # If the first quote already gapped through the allowed band, don't assume a fill.
    if (o - s.anchor) * s.side < -0.25 * s.distance:
        return "gap"
    return limit(s, tick)


def step(p, bar, mult, immediate):
    t, o, h, l, c, v = bar
    d = p.signal.side
    if t == p.signal.at and not immediate:
        # The favorable extreme may have preceded the fill. Keep the adverse extreme only.
        if d > 0:
            h = p.entry
        else:
            l = p.entry
    return p.advance(t + 60, h - d * p.tick, l - d * p.tick, c - d * p.tick, o - d * p.tick, mult)


def isolated(e, immediate=False):
    px = entry(e, immediate=immediate)
    if isinstance(px, str):
        return None
    qty = size_for(e.s, px, e.spec, CAPITAL, CAPITAL, e.s.features[-1])
    if not qty:
        return None
    p = Position.open(e.s, px, qty, e.spec, "split")
    for bar in e.bars:
        if step(p, bar, 1, immediate):
            return p.net / (qty * e.s.distance)
    raise ValueError("Unsettled observation")


def replay(items, scores, mult=1, immediate=False):
    if not items or len(items) != len(scores):
        raise ValueError("Invalid replay inputs")
    book = defaultdict(list)
    for e, score in zip(items, scores):
        if score > 0:
            book[e.s.at].append((score, e))
    active = []
    trades = []
    skips = Counter()
    risk = RiskLimits()
    peak = balance = CAPITAL
    dd = 0.0
    halt = False
    for now in range(items[0].s.at, items[-1].s.at + 1801, 60):
        remaining = []
        equity = balance
        margin = 0.0
        for p, e, score in active:
            bar = e.bars[(now - e.s.at) // 60 - 1]
            result = step(p, bar, mult, immediate)
            if result:
                balance += p.net
                equity += p.net
                risk.settled(now, p.net)
                trades.append(
                    dict(
                        symbol=e.s.symbol,
                        side=e.s.side,
                        signal=e.s.at,
                        closed=now,
                        entry=p.entry,
                        qty=p.qty,
                        exit=result[0],
                        reason=result[1],
                        net=p.net,
                        fees=p.fees,
                        score=score,
                    )
                )
            else:
                remaining.append((p, e, score))
                mark = adverse(bar[4] - p.tick * e.s.side, -e.s.side, p.tick, mult)
                equity += p.net + p.left * ((mark - p.entry) * e.s.side - (mark + p.entry) * FEE * mult)
                margin += p.entry * p.left * (1 / TIERS.get(e.s.symbol, (5, 0.03))[0] + FEE * mult)
        active = remaining
        peak = max(peak, equity)
        dd = max(dd, 1 - equity / peak)
        halt = halt or equity <= 0.8 * CAPITAL
        for score, e in sorted(book[now], key=lambda x: (-x[0], x[1].s.symbol)):
            if halt or not risk.allowed(now, e.s, [p for p, _, _ in active]):
                skips["risk"] += 1
                continue
            px = entry(e, mult, immediate)
            if isinstance(px, str):
                skips[px] += 1
                continue
            cap = min(balance, equity)
            qty = size_for(e.s, px, e.spec, cap, cap - margin, e.s.features[-1])
            if qty <= 0:
                skips["size"] += 1
                continue
            active.append((Position.open(e.s, px, qty, e.spec, "split"), e, score))
            margin += qty * px * (1 / TIERS.get(e.s.symbol, (5, 0.03))[0] + FEE * mult)
    if active or sum(skips.values()) + len(trades) != sum(len(v) for v in book.values()):
        raise ValueError("Unaccounted trade or candidate")
    gains = sum(max(0, t["net"]) for t in trades)
    losses = -sum(min(0, t["net"]) for t in trades)
    return (
        dict(
            trades=len(trades),
            wins=sum(t["net"] > 0 for t in trades),
            net=balance - CAPITAL,
            fees=sum(t["fees"] for t in trades),
            drawdown=dd,
            pf=gains / losses if losses else None,
            skips=dict(skips),
        ),
        trades,
    )


def metrics(items, model=None, immediate=False, *, predict=expected_net):
    scores = [predict(model, e.s) if model else 1.0 for e in items]
    result, trades = replay(items, scores, immediate=immediate)
    stress, _ = replay(items, scores, 2, immediate)
    triple, _ = replay(items, scores, 3, immediate)
    result.update(
        candidates=len(items),
        positive_ev=sum(x > 0 for x in scores),
        max_score=max(scores) if model else None,
        stress_net=stress["net"],
        stress_trades=stress["trades"],
        triple_net=triple["net"],
    )
    return result, trades


def eligible(items):
    valid = []
    for e in items:
        r = isolated(e)
        if r is not None:
            e.outcomes["split"] = r
            valid.append(e)
    return valid


def comparison(items):
    paired = []
    missed = []
    for e in items:
        base = isolated(e, True)
        wait = isolated(e)
        if base is not None:
            if wait is not None:
                paired.append(wait - base)
            else:
                missed.append(base)
    return dict(
        immediate=metrics(items, immediate=True)[0],
        limit=metrics(items)[0],
        paired=len(paired),
        delta_r=sum(paired) / len(paired) if paired else None,
        missed=len(missed),
        missed_r=sum(missed) / len(missed) if missed else None,
    )


def study(end, days):
    if hashlib.sha256(Path(__file__).with_name("OKX_V32_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("Study plan changed")
    items, missing, conflicts = load(end, days)
    out = ROOT / f"pullback-{end}"
    out.mkdir(exist_ok=True)
    report = dict(cutoff=end, missing=missing, conflicts=conflicts, plan=PLAN, passed=False)
    test = split(items, end - 9 * DAY, end)
    if days == 28:
        train = eligible(split(items, end - 28 * DAY, end - 15 * DAY))
        calibration = eligible(split(items, end - 15 * DAY, end - 12 * DAY))
        selection = split(items, end - 12 * DAY, end - 9 * DAY)
        print(
            end,
            "train/cal/select/test",
            len(train),
            len(calibration),
            len(selection),
            len(test),
            missing,
            conflicts,
            flush=True,
        )
        if not train or not calibration or not selection:
            raise ValueError("Insufficient data")
        models = {}
        candidates = {}
        for name in ("ridge", "lightgbm"):
            m = fit(
                train, calibration, "split", name, end, fields=FIELDS, predict=expected_net, target=TARGET
            )
            models[m["choice"]] = m
            candidates[m["choice"]] = metrics(selection, m)[0]
            if "trees" in m:
                candidates[m["choice"]]["splitting_trees"] = sum("split_index" in t for t in m["trees"])
        viable = [k for k, x in candidates.items() if x["trades"]]
        choice = max(
            viable or list(candidates), key=lambda k: (candidates[k]["stress_net"], candidates[k]["net"])
        )
        model = models[choice]
        store(out / "model.json", model)
        model = json.loads((out / "model.json").read_text())
        report.update(
            train=len(train),
            calibration=len(calibration),
            selection=candidates,
            choice=choice,
            model_id=model_id(model),
            windows=[],
        )
        for i in (9, 6, 3):
            start = end - i * DAY
            window = split(items, start, start + 3 * DAY)
            report["windows"].append(dict(start=start, end=start + 3 * DAY, **metrics(window, model)[0]))
        result, trades = metrics(test, model)
        report.update(result)
        report["calibration_issue"] = calibration_issue(report, model)
        report["passed"] = bool(
            accept(report) and not missing and not conflicts and not report["calibration_issue"]
        )
        store(out / "trades.json", trades)
        if end == LAST:
            additional = split(items, end, end + 57600)
            report["additional"] = (
                dict(model=metrics(additional, model)[0], comparison=comparison(additional))
                if additional
                else None
            )
    report["comparison"] = comparison(test)
    store(out / "report.json", report)
    print(end, report.get("trades"), report.get("net"), report["passed"], report["comparison"], flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--end", required=True, type=int, choices=dict(BATCHES))
    end = ap.parse_args().end
    study(end, dict(BATCHES)[end])
