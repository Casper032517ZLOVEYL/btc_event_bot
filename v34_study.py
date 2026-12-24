"""V3.4 chronological public L2 replay. No access to the active trial."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
import hashlib
import numpy as np
from .v34_data import UNIVERSE, DIR, START, END, DAY, ROOT
from . import v34_flow, v34_books
from .v34_policy import STYLES, PLAN, FIELDS, TARGET, style, signal, confirm, expected_net, admissible
from .v33_policy import enrich, group
from .v32_data import LAST, read, SYMBOLS
from .v32_policy import model_id, calibration_issue
from .v3_history import store
from .v3_policy import Position, RiskLimits, accept, size_for, adverse, entry_filter
from .v3_study import split
from .v31_study import fit
from .swap_paper import CAPITAL, FEE, TIERS


@dataclass
class Opportunity:
    s: object
    spec: dict
    quotes: object
    lag: int
    outcomes: dict


def inputs(start_at=START, end=END):
    groups = [ROOT / f"bars-{t}-28" for t in (LAST - 28 * DAY, LAST)]
    start = start_at - 144 * 300
    histories = {}
    for sym in SYMBOLS.values():
        bars = [r for folder in groups for r in read(folder, sym) if start <= r[0] < end]
        if [r[0] for r in bars] != list(range(start, end, 300)):
            raise ValueError("Bar gaps " + sym)
        histories[sym] = bars
    specs = read(groups[-1], "specs")
    for sym in UNIVERSE:
        times = {int(t) for f in groups for t in read(f, "funding")[sym] if start_at <= int(t) <= end}
        if times != set(range(start_at, end + 1, 28800)) or specs[sym] != read(groups[0], "specs")[sym]:
            raise ValueError("Funding or specs")
    return histories, specs


def quote_ok(row, now):
    return 0 < now * 1000 - row[0] < 5000 and 0 < row[1] < row[2]


def first_update(s, q, volume):
    for lag in range(11, 14):
        row = q[lag - 1]
        if not quote_ok(row, s.at + lag) or row[0] <= (s.at + 10) * 1000 or row[0] <= q[lag - 2, 0]:
            continue
        buy, sell = volume[lag - 11 : lag - 11 + 30].sum(axis=0)
        if buy + sell > 0 and s.side * (buy - sell) >= 0 and admissible(s, *row[1:5]):
            return lag
    return None


def entry(e, mult):
    s = e.s
    row = e.quotes[e.lag - 1]
    px = adverse(float(row[2 if s.side > 0 else 1]), s.side, e.spec["tickSz"], mult)
    if not entry_filter(s, px, (s.at // 28800 + 1) * 28800):
        return None
    return px, min(float(row[4 if s.side > 0 else 3]), s.features[-1])


def quote(e, now):
    row = e.quotes[now - e.s.at - 1]
    if not quote_ok(row, now):
        return None
    return float(row[1 if e.s.side > 0 else 2])


def isolated(e):
    order = entry(e, 1)
    if not order:
        return None
    px, cap = order
    qty = size_for(e.s, px, e.spec, CAPITAL, CAPITAL, cap)
    if qty <= 0:
        return None
    p = Position.open(e.s, px, qty, e.spec, "split")
    for t in range(e.s.at + e.lag + 1, e.s.at + 1816):
        x = quote(e, t)
        if x is not None and p.advance(t, x, x, x, x):
            return p.net / (p.qty * e.s.distance)
    raise ValueError("Missing exit")


def generate(start_at=START, end=END):
    histories, specs = inputs(start_at, end)
    counts = Counter()
    items = []
    breakdown = {}
    for sym in UNIVERSE:
        bars = histories[sym]
        spec = specs[sym]
        start = counts.copy()
        books = np.concatenate(
            [np.load(v34_books.path(sym, t), allow_pickle=False) for t in range(start_at, end, DAY)]
        )
        volume = np.concatenate(
            [np.load(v34_flow.path(sym, t), allow_pickle=False) for t in range(start_at, end + 1, DAY)]
        )[28800 : 28800 + end - start_at]
        if books.shape != (end - start_at, 7) or volume.shape != (end - start_at, 2):
            raise ValueError("grid")
        actual = volume.reshape(-1, 300, 2).sum(axis=(1, 2))
        errors = ~np.isclose(actual, [b[5] for b in bars[144:]], atol=1e-5, rtol=1e-9)
        counts["volume_conflicts"] += int(errors.sum())
        counts["bars"] += len(actual)
        counts["book_seconds"] += int(np.count_nonzero(books[:, 0]))
        for i in range(144, len(bars) - 6):
            s = signal(sym, bars[i - 144 : i], spec["tickSz"])
            if not s:
                continue
            counts["setup"] += 1
            counts[STYLES[s.features[0]]] += 1
            s = enrich(s, {k: histories[k][i - 49 : i] for k in group(sym)})
            if s is None:
                counts["no_context"] += 1
                continue
            j = s.at - start_at
            if j < 20:
                continue
            q = books[j : j + 1815]
            buy, sell = volume[j - 20 : j + 10].sum(axis=0)
            s = confirm(s, q[5:10], float(buy), float(sell))
            if not s:
                continue
            counts["confirmed"] += 1
            lag = first_update(s, q, volume[j - 19 : j + 13])
            if lag is None:
                continue
            counts["fresh_entry"] += 1
            e = Opportunity(s, spec, q.copy(), lag, {})
            value = isolated(e)
            if value is not None:
                e.outcomes["split"] = value
                counts["labels"] += 1
            items.append(e)
        breakdown[sym] = dict(counts - start)
        print(sym, breakdown[sym], flush=True)
    return sorted(items, key=lambda e: (e.s.at, e.s.symbol)), dict(counts), breakdown


def simulate(events, mult, *, position=Position, mode="split"):
    queue = defaultdict(list)
    for score, e in events:
        queue[e.s.at + e.lag].append((score, e))
    active = []
    balance = peak = CAPITAL
    dd = 0.0
    halted = False
    limits = RiskLimits()
    trades = []
    skips = Counter()
    gaps = 0
    now = min(queue, default=0)
    steps = iter(sorted(queue))
    next_open = next(steps, None)
    while active or next_open is not None:
        if not active:
            now = next_open
        keep = []
        equity = balance
        margin = 0.0
        stale = False
        for p, e in active:
            x = quote(e, now)
            if x is None:
                stale = True
                gaps += 1
                keep.append((p, e))
                continue
            result = p.advance(now, x, x, x, x, mult)
            if result:
                equity += p.net
                balance += p.net
                trades.append(
                    dict(
                        at=e.s.at + e.lag,
                        closed=now,
                        symbol=e.s.symbol,
                        side=e.s.side,
                        style=style(e.s),
                        entry=p.entry,
                        exit=result[0],
                        reason=result[1],
                        net=p.net,
                        fees=p.fees,
                    )
                )
                limits.settled(now, p.net)
            else:
                mark = adverse(x, -e.s.side, p.tick, mult)
                equity += p.net + p.left * (
                    (mark - p.entry) * p.signal.side - (mark + p.entry) * FEE * mult
                )
                margin += p.left * p.entry * (1 / TIERS.get(e.s.symbol, (5,))[0] + FEE * mult)
                keep.append((p, e))
        active = keep
        if not stale:
            peak = max(peak, equity)
            dd = max(dd, 1 - equity / peak)
            halted = halted or equity <= 0.8 * CAPITAL
        if next_open == now:
            for score, e in sorted(queue[now], key=lambda x: (-x[0], x[1].s.symbol)):
                if halted or stale or not limits.allowed(now, e.s, [p for p, _ in active]):
                    skips["risk"] += 1
                    continue
                order = entry(e, mult)
                if not order:
                    skips["price_or_funding"] += 1
                    continue
                px, cap = order
                qty = size_for(e.s, px, e.spec, min(balance, equity), min(balance, equity) - margin, cap)
                if not qty:
                    skips["size"] += 1
                    continue
                active.append((position.open(e.s, px, qty, e.spec, mode), e))
                margin += qty * px * (1 / TIERS.get(e.s.symbol, (5,))[0] + FEE * mult)
                mark = adverse(quote(e, now), -e.s.side, e.spec["tickSz"], mult)
                equity += qty * ((mark - px) * e.s.side - (mark + px) * FEE * mult)
                dd = max(dd, 1 - equity / peak)
                halted = halted or equity <= 0.8 * CAPITAL
            next_open = next(steps, None)
        now += 1
    if len(trades) + sum(skips.values()) != len(events):
        raise ValueError("Unaccounted trades")
    gains = sum(max(0, t["net"]) for t in trades)
    losses = -sum(min(0, t["net"]) for t in trades)
    return (
        dict(
            trades=len(trades),
            wins=sum(t["net"] > 0 for t in trades),
            fees=sum(t["fees"] for t in trades),
            net=balance - CAPITAL,
            pf=gains / losses if losses else None,
            drawdown=dd,
            skips=dict(skips),
            gaps=gaps,
        ),
        trades,
    )


def evaluate(items, models=None, **execution):
    selected = []
    for e in items:
        if models is None:
            score = 1
        elif style(e.s) in models:
            score = expected_net(models[style(e.s)], e.s)
        else:
            continue
        if score > 0:
            selected.append((score, e))
    metrics, trades = simulate(selected, 1, **execution)
    stress, _ = simulate(selected, 2, **execution)
    metrics.update(
        candidates=len(items),
        positive=len(selected) if models is not None else None,
        stress_net=stress["net"],
        stress_trades=stress["trades"],
        stress_gaps=stress["gaps"],
    )
    return metrics, trades


def fit_and_test(data, counts, by_symbol, *, mode="split", target=TARGET, plan=PLAN, position=Position):
    models = {}
    calibration = {}
    for name in STYLES:
        rows = [e for e in data if e.outcomes and style(e.s) == name]
        train = split(rows, START, END - 15 * DAY)
        cal = split(rows, END - 15 * DAY, END - 12 * DAY)
        info = calibration[name] = dict(train=len(train), calibration=len(cal))
        if not train or not cal:
            info["issue"] = "训练或校准无样本"
            continue
        fitted = fit(train, cal, mode, "ridge", END, fields=FIELDS, predict=expected_net, target=target)
        info.update(slope=fitted["slope"], issue=calibration_issue(info, fitted))
        if not info["issue"]:
            models[name] = fitted
    print("calibration", calibration, flush=True)
    model = dict(
        version=3,
        target=target,
        choice="regime-ridge",
        mode=mode,
        cutoff=END,
        models=models,
        universe=list(UNIVERSE),
        plan=plan,
    )
    test = split(data, END - 9 * DAY, END)
    report, trades = evaluate(test, models, position=position, mode=mode)
    selection = evaluate(split(data, END - 12 * DAY, END - 9 * DAY), models, position=position, mode=mode)[
        0
    ]
    report.update(
        version=3,
        plan=plan,
        cutoff=END,
        choice=model["choice"],
        model_id=model_id(model),
        calibration=calibration,
        counts=counts,
        by_symbol=by_symbol,
        selection={model["choice"]: selection},
        windows=[],
        historical_mark_and_predicted_rate=False,
    )
    for n in (9, 6, 3):
        start = END - n * DAY
        report["windows"].append(
            dict(
                start=start,
                end=start + 3 * DAY,
                **evaluate(split(test, start, start + 3 * DAY), models, position=position, mode=mode)[0],
            )
        )
    report["passed"] = bool(
        accept(report)
        and models
        and not counts["volume_conflicts"]
        and not counts.get("no_context")
        and not report["gaps"]
        and not report["stress_gaps"]
        and all(not w["gaps"] and not w["stress_gaps"] for w in [selection, *report["windows"]])
    )
    return report, model, trades, test


def run():
    if hashlib.sha256(Path(__file__).with_name("OKX_V34_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("plan")
    data, counts, by_symbol = generate()
    report, model, trades, test = fit_and_test(data, counts, by_symbol)
    for name in (*STYLES, "all"):
        samples = [e for e in test if name == "all" or style(e.s) == name]
        diag, records = evaluate(samples)
        report.setdefault("diagnostic", {})[name] = diag
        if name == "all":
            store(DIR / "diagnostic_trades.json", records)
    store(DIR / "model.json", model)
    store(DIR / "report.json", report)
    store(DIR / "trades.json", trades)
    print(report, flush=True)


if __name__ == "__main__":
    run()
