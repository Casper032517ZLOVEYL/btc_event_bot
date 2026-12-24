"""Train-only gross direction tests and replay-consistent, post-cost labels."""

from collections import Counter
from . import v6_policy as policy
from .v4_batch import START, CAL, DAY, SYMS
from .v4_replay import order, quote, potential_liquidation, simulate
from .v4_policy import sizing as old_size
from .v5_raw import Costs, total, EXECUTIONS
from .swap_paper import CAPITAL


def split(data, start, stop):
    # At a UTC split (also a funding time) the mandatory early exit ensures
    # no trade can touch the next period. Other splits require a full purge.
    return [
        e
        for e in data
        if start <= e.s.at and min(e.s.at + max(policy.MINUTES) * 60, e.calendar - 60) < stop
    ]


def capacity(training):
    result = {sym: Counter(candidates=0, before=0, after=0, unfilled=0) for sym in SYMS}
    for e in training:
        row = result[e.s.symbol]
        row["candidates"] += 1
        fill = order(e, "market", 1)
        if fill is None:
            row["unfilled"] += 1
            continue
        _, px, depth = fill
        args = e.s, px, e.spec, depth, CAPITAL, CAPITAL, 0
        row["before"] += int(old_size(*args) is not None)
        terms = policy.sizing(*args)
        if terms:
            row["after"] += 1
            row[f"lev_{terms[1]}"] += 1
    return result


def replay(scored, key, stress=True):
    m, records = simulate(scored, *key, 1, attribution=Costs, engine=policy)
    m.update(
        total(records, m),
        scored=len(scored),
        extended=sum(r["closed"] > (r["at"] // 300) * 300 + policy.CHECKPOINT for r in records),
    )
    if stress:
        check, _ = simulate(scored, *key, 2, engine=policy)
        m.update(
            stress_net=check["net"],
            stress_flags=check["flags"],
            stress_dd=check["drawdown"],
            stress_trades=check["trades"],
        )
    return m, records


def label(e, key):
    fill = order(e, key[0], 1)
    if not fill:
        return None
    at, px, depth = fill
    terms = policy.sizing(e.s, px, e.spec, depth, CAPITAL, CAPITAL, 0)
    if not terms:
        return None
    qty, lev, mmr, _ = terms
    p = policy.open_position(e, key[1], px, qty)
    for t in range(at + 1, e.s.at + p.timeout + 1):
        x = quote(e, t)
        if x is None:
            return None
        reason = p.advance(t, x, x, x, x)
        if reason:
            if t >= e.calendar or potential_liquidation(e, px, lev, mmr, at, t) is not False:
                return None
            return p.net / (qty * e.s.distance), int(reason[1] == "止损" and t - at <= 900 and p.net < 0)
    raise ValueError("Unclosed V6 label")


def labels(rows, key):
    for e in rows:
        if key not in e.outcomes:
            e.outcomes[key] = label(e, key)


def screen(training, key):
    if any(e.s.at >= CAL for e in training):
        raise ValueError("Raw screen may only use training events")
    tests = {}
    pools = {a: [] for a in policy.ASSETS}
    for asset in policy.ASSETS:
        for style in policy.FOCUS:
            rows = [e for e in training if e.asset == asset and e.s.features[0] == style]
            windows = []
            for a, b in ((0, 4), (4, 8), (8, 13)):
                begin, end = START + a * DAY, START + b * DAY
                scores = [(0.0, e) for e in split(rows, begin, end)]
                metrics, _ = replay(scores, key, False)
                windows.append(dict(metrics, start=begin, end=end))
            accepted = policy.passed(windows)
            if accepted:
                pools[asset].append(style)
            fields = (
                "scored",
                "trades",
                "gross",
                "net",
                "fees",
                "spread",
                "slippage",
                "limit_delta",
                "extended",
            )
            tests[f"{asset}-{style}"] = dict(
                asset=asset,
                style=style,
                passed=accepted,
                windows=windows,
                **{k: sum(w[k] for w in windows) for k in fields},
            )
    return tests, pools
