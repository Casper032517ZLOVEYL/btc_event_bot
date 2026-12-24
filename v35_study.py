"""Frozen adaptive-exit comparison and profit validation, never opens the active wallet."""

import hashlib
from pathlib import Path
from statistics import mean
from collections import Counter
from .v34_study import generate, fit_and_test, quote, entry, evaluate, split
from .v34_policy import style
from .v34_data import DAY, END, ROOT, DIR as OLD
from .v32_data import read
from .v3_history import store
from .v3_policy import Position, size_for, adverse
from .swap_paper import CAPITAL, FEE
from .v35_policy import AdaptivePosition, MODE, TARGET, PLAN, validated

DIR = ROOT / "v35"
EXEC = dict(position=AdaptivePosition, mode=MODE)


def path_result(e, px, qty, adaptive):
    p = (AdaptivePosition if adaptive else Position).open(
        e.s, px, qty, e.spec, MODE if adaptive else "split"
    )
    best = 0.0
    gaps = 0
    for t in range(e.s.at + e.lag + 1, e.s.at + 1816):
        x = quote(e, t)
        if x is None:
            gaps += 1
            continue
        mark = adverse(x, -e.s.side, p.tick)
        best = max(best, p.net + p.left * ((mark - p.entry) * e.s.side - (mark + p.entry) * FEE))
        result = p.advance(t, x, x, x, x)
        if result:
            return dict(
                net=p.net,
                fees=p.fees,
                r=p.net / (qty * e.s.distance),
                reason=result[1],
                closed=t,
                stop=p.stop,
                gap_through_stop=bool(
                    result[1] in ("止损", "移动保护") and (x - p.stop) * e.s.side < -p.tick * 0.5
                ),
                protected=getattr(p, "protected", False),
                peak_net=best,
                gaps=gaps,
            )
    raise ValueError("Missing exit")


def paired(rows):
    pairs = []
    for e in rows:
        if "split" not in e.outcomes:
            continue
        px, cap = entry(e, 1)
        qty = size_for(e.s, px, e.spec, CAPITAL, CAPITAL, cap)
        before = path_result(e, px, qty, False)
        if abs(before["r"] - e.outcomes["split"]) > 1e-10:
            raise ValueError("Baseline drift")
        after = path_result(e, px, qty, True)
        e.outcomes[MODE] = after["r"]
        pairs.append(
            dict(
                at=e.s.at + e.lag,
                symbol=e.s.symbol,
                side=e.s.side,
                style=style(e.s),
                price=px,
                qty=qty,
                before=before,
                after=after,
                delta=after["net"] - before["net"],
            )
        )
    return pairs


def ratios(trades):
    wins = [t["net"] for t in trades if t["net"] > 0]
    losses = [-t["net"] for t in trades if t["net"] < 0]
    return dict(
        avg_win=mean(wins) if wins else None,
        avg_loss=mean(losses) if losses else None,
        payoff_ratio=mean(wins) / mean(losses) if wins and losses else None,
        per_trade=mean(t["net"] for t in trades) if trades else None,
        reasons=dict(Counter(t["reason"] for t in trades)),
    )


def diagnostic(items, pairs):
    stats = {}
    for label, options in (("before", {}), ("after", EXEC)):
        result, records = evaluate(items, **options)
        result.update(ratios(records))
        matched = [t[label] for t in pairs]
        result["paired"] = dict(
            count=len(matched),
            mean_r=mean(t["r"] for t in matched) if matched else None,
            lost_profit=sum(t["peak_net"] > 0 and t["net"] <= 0 for t in matched),
            gaps=sum(t["gaps"] for t in matched),
            protected=sum(t["protected"] for t in matched),
            gap_stops=sum(t["gap_through_stop"] for t in matched),
            **ratios(matched)
        )
        stats[label] = result
    stats.update(
        improved=sum(t["delta"] > 1e-8 for t in pairs), worse=sum(t["delta"] < -1e-8 for t in pairs)
    )
    return stats


def run():
    if hashlib.sha256(Path(__file__).with_name("OKX_V35_PLAN.md").read_bytes()).hexdigest() != PLAN:
        raise ValueError("Plan changed")
    DIR.mkdir(exist_ok=True)
    rows, counts, symbols = generate()
    previous = read(OLD, "report")
    if counts != previous["counts"]:
        raise ValueError("Inputs differ from V3.4")
    all_pairs = paired(rows)
    report, model, trades, test = fit_and_test(rows, counts, symbols, target=TARGET, plan=PLAN, **EXEC)
    if validated(report, model) != report["passed"]:
        raise ValueError("Validation mismatch")
    report.update(ratios(trades))
    store(DIR / "model.json", model)
    model = read(DIR, "model")
    keys = {(e.s.at + e.lag, e.s.symbol) for e in test}
    pairs = [t for t in all_pairs if (t["at"], t["symbol"]) in keys]
    report["diagnostic"] = diagnostic(test, pairs)
    if any(
        report["diagnostic"]["before"][k] != previous["diagnostic"]["all"][k]
        for k in ("net", "trades", "stress_net", "wins")
    ):
        raise ValueError("Prior execution mismatch")
    extra, counts, _ = generate(END, END + DAY)
    extra = split(extra, END, END + DAY)
    extra_pairs = paired(extra)
    extra_stats, _ = evaluate(extra, model["models"], **EXEC)
    report["additional"] = dict(
        counts=counts, validation=extra_stats, diagnostic=diagnostic(extra, extra_pairs)
    )
    store(DIR / "trades.json", trades)
    store(DIR / "paired.json", dict(test=pairs, additional=extra_pairs))
    store(DIR / "report.json", report)
    print(report, flush=True)


if __name__ == "__main__":
    run()
