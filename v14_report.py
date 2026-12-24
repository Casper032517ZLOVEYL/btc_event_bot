"""Read frozen paper results and reconcile fills. Does not rerun the test."""

import csv, json, statistics
from datetime import datetime, timezone
from math import isclose, isfinite
from . import v14_replay as r
from .v14_data import OUT, START, END, DAY
from .v14_policy import CASES, CHECKEXIT

LABELS = dict(
    v11="V11 · 30 min",
    entry="Entry only",
    checkpoint="Grace only",
    combined="V14 · combined",
    fixed15="15 min",
    fixed45="45 min",
    fixed60="60 min",
)


def ensure(ok):
    if not ok:
        raise ValueError("Report and frozen evidence differ")


def utc(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def records(panels):
    return [t for p in panels for t in p["records"]]


def index(panels):
    ts = records(panels)
    look = {(t["signal"], t["symbol"]): t for t in ts}
    ensure(len(ts) == len(look))
    return look


def verify_panel(p, a, b):
    m, ts = p["metrics"], p["records"]
    ensure(
        m["start"] == a
        and m["end"] == b
        and m["signals"] >= len(ts) == m["trades"]
        and m["wins"] == sum(t["net"] > 0 for t in ts)
    )
    ensure(all(isfinite(m[k]) for k in ("gross", "net", "drawdown", "stress_net", "triple_net")))
    ensure(all(not m[k] for k in ("flags", "stress_flags", "triple_flags")))
    for t in ts:
        ensure(a <= t["signal"] < t["at"] < t["closed"] < b and t["side"] == -1)
        ensure(
            isclose(
                t["net"],
                t["gross"] - t["fees"] - t["slippage"] - t["spread"] + t["limit_delta"],
                abs_tol=1e-7,
            )
        )
    for k in ("net", "gross", "fees"):
        ensure(isclose(sum(t[k] for t in ts), m[k], abs_tol=1e-7))


def load():
    r.check()
    dev = json.loads(r.DEV.read_text())
    test = json.loads(r.TEST.read_text())
    ensure(dev["frozen"] == test["frozen"] == r.identity() and test["dev_sha"] == r.cache.digest(r.DEV))
    rows, hold = dev["results"], test["results"]
    ensure(set(rows) == set(CASES) and set(hold) == {"v11", "combined"})
    ensure(r.dev_issues(rows) == dev["issues"] and r.test_issues(hold) == test["issues"])
    for ps in rows.values():
        ensure(len(ps) == 3)
        for p, (a, b) in zip(ps, r.PERIODS):
            verify_panel(p, a, b)
    for p in hold.values():
        verify_panel(p, START, END)
        ensure(
            [(x["start"], x["end"]) for x in p["halves"]]
            == [(START, START + 14 * DAY), (START + 14 * DAY, END)]
        )
    ensure(hold["v11"]["audit"] == hold["combined"]["audit"])
    return dev, test


def number(n, fmt=".2f"):
    return "—" if n is None else format(n, fmt)


def row(k, panels):
    ts = records(panels)
    s = r.summarize(ts)
    ms = [p["metrics"] for p in panels]

    def total(key):
        return sum(m[key] for m in ms)

    return f"| {LABELS[k]} | {total('signals')} | {s['wins']}/{s['trades']} | {number(s['rate'],'.1%')} | {s['gross']:+.2f} | {s['net']:+.2f} | {number(s['pf'])} | {total('stress_net'):+.2f} ({total('stress_trades')}) | {total('triple_net'):+.2f} ({total('triple_trades')}) | {max(m['drawdown'] for m in ms):.2%} |"


def export(name, rows):
    if not rows:
        return
    with (OUT / f"OKX-V14-{name}.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def main():
    dev, test = load()
    rows, hold = dev["results"], test["results"]
    groups = {k: index(ps) for k, ps in rows.items()}
    base = groups["v11"]
    affected = [
        i for i, t in base.items() if t["reason"] == CHECKEXIT and t["closed"] == t["signal"] + 1800
    ]
    remaining = [i for i in base if i not in affected]
    grace = [
        i
        for i in affected
        if i in groups["checkpoint"] and groups["checkpoint"][i]["closed"] > base[i]["closed"]
    ]
    removed = [i for i in base if i not in groups["entry"]]
    same = sum(groups["checkpoint"][i]["net"] - base[i]["net"] for i in grace)
    may = {k: index([ps]) for k, ps in hold.items()}
    hold_keys = [
        i for i, t in may["v11"].items() if t["reason"] == CHECKEXIT and t["closed"] == t["signal"] + 1800
    ]
    delayed = [
        i for i in hold_keys if i in may["combined"] and may["combined"][i]["closed"] > i[0] + 1800
    ]
    delta = sum(may["combined"][i]["net"] - may["v11"][i]["net"] for i in delayed)
    audit = hold["v11"]["audit"]
    m = hold["combined"]["metrics"]
    dt = sum(t["net"] for t in records(rows["combined"])) - sum(t["net"] for t in records(rows["v11"]))
    header = [
        "| Rule | Signals | Wins/fills | Win rate | Gross | Net | PF | 2× net (fills) | 3× net (fills) | Worst DD |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    lines = [
        "# V11 short strategy · 30-minute exit review",
        "",
        "**Keep the existing simulated ledger.** No release. All amounts are modeled USDT. All dates are UTC in 2026.",
        "",
        f"The combined change differed from V11 by {dt:+.3f} in development and {m['net']-hold['v11']['metrics']['net']:+.3f} on the independent historical check. Development used {sum(p['metrics']['clusters'] for p in rows['combined'])} non-overlapping exposure periods. The original admission screen requires 60 fills and 40 such periods.",
        "",
        "## Independent check · May 1–28",
        "",
        "Only the original and the combined rule were tested. The period predates development and was held out from selection. Forward testing is still outstanding.",
        "",
        *header,
    ]
    for k, p in hold.items():
        lines.append(row(k, [p]))
    lines += [
        "",
        "| Rule | May 1–14 net | May 15–28 net | Net excluding best day |",
        "|---|---:|---:|---:|",
    ]
    for k, p in hold.items():
        a, b = p["halves"]
        lines.append(
            f"| {LABELS[k]} | {a['net']:+.3f} | {b['net']:+.3f} | {r.summarize(p['records'])['without_best_day']:+.3f} |"
        )
    lines += [
        "",
        f"Across 12 contracts there were {audit['shapes']} hourly short setups, {audit['pressure']} after the trade-flow check and {audit['confirmed']} after depth and update confirmation. The audit matched {audit['matched']:,} five-minute volume buckets across {audit['flow']} contract-days of trades and verified {audit['books']} contract-days of actual order books for the relevant opportunities. All funding calendars and mark ranges were checked. No bar prices were used as fills.",
        "",
        f"V11 exited {len(hold_keys)} trades at the 30-minute profit check. V14 extended {len(delayed)} of them. Their paired net difference was {delta:+.3f} USDT. Small sample sizes limit interpretation.",
        "",
        "## Development · August 13 to December 16",
        "",
        "Each of the three 42-day blocks starts independently at 1,000 USDT. Totals sum the blocks. Drawdown is the worst within a single block. The 15-, 45- and 60-minute rules are diagnostics only.",
        "",
        *header,
    ]
    for k in CASES:
        lines.append(row(k, rows[k]))
    lines += [
        "",
        "| Rule | Aug 13–Sep 23 | Sep 24–Nov 4 | Nov 5–Dec 16 | Without best block |",
        "|---|---:|---:|---:|---:|",
    ]
    for k in CASES:
        vals = [p["metrics"]["net"] for p in rows[k]]
        lines.append(
            f"| {LABELS[k]} | " + " | ".join(f"{v:+.3f}" for v in vals + [sum(vals) - max(vals)]) + " |"
        )
    lines += [
        "",
        "## What happened at the 30-minute check",
        "",
        f"V11 closed {len(affected)} trades for insufficient net profit at minute 30. The grace rule extended {len(grace)} of these and changed their combined result by {same:+.3f}. The entry screen alone removed {len(removed)} V11 trade(s) worth {sum(base[i]['net'] for i in removed):+.3f}.",
        "",
        "The table follows the same baseline entries using symbol and signal time. This group was selected by V11 exit outcome and cannot itself be used as an entry rule.",
        "",
        "| Rule | Matched | Closed later than minute 30 | Profitable at exit | Net |",
        "|---|---:|---:|---:|---:|",
    ]
    for k in CASES:
        x = [groups[k][i] for i in affected if i in groups[k]]
        lines.append(
            f"| {LABELS[k]} | {len(x)} | {sum(t['closed']>t['signal']+1800 for t in x)} | {sum(t['net']>0 for t in x)} | {sum(t['net'] for t in x):+.3f} |"
        )
    lines += ["", "| V11 cohort | Median favorable move | Median adverse move |", "|---|---:|---:|"]
    for name, keys in [("30-minute exits", affected), ("Other exits", remaining)]:
        if keys:
            lines.append(
                f"| {name} | {statistics.median(base[i]['best_r'] for i in keys):.3f} R | {statistics.median(base[i]['adverse_r'] for i in keys):.3f} R |"
            )
    lines += [
        "",
        "These moves use executable asks through the earlier of exit or minute 30, relative to the entry fill, before closing costs. One R is the original stop distance times quantity.",
        "",
        "## Method and controls",
        "",
        "Skip entries if the quoted round-trip cost exceeds 0.25 R. At signal minute 30, a nonpositive position within 0.10 R of flat can continue if the ask is below the minute-25 ask. During grace, check each available second and exit if modeled net falls below −0.10 R. At minute 45 close unless profitable. Gaps and execution costs can cause worse realized exits. Existing stops, trailing protection, risk budgets, cooling periods, position caps and funding cutoffs still apply.",
        "",
        "Gross uses contemporaneous midpoints at matched entry and exit times. Net accounts for bid/ask, simulated limit execution, fees, slippage and rounding. Higher costs trigger a fresh simulation and can change fills. The existing contract specifications and costs are modeling assumptions. Queue position, actual network delay and realized account fees are unknown.",
        "",
        f"The 7-rule development run took {dev['seconds']:.2f} seconds with cached inputs, excluding process startup and fresh archive collection. All 38 V11 development fills reproduced the prior ledger.",
        "",
        "No wallet reset. The historical screen failed. The 300 out-of-sample fills, separate nine-day forward evaluation and three-day blind test remain unverified.",
        "",
        "Sources include [OKX historical data](https://www.okx.com/historical-data) and the [frozen plan](../btc_event_bot/OKX_V14_PLAN.md).",
        "",
    ]
    (OUT / "OKX-V14-report.md").write_text("\n".join(lines))
    export(
        "fills",
        [
            dict(sample=stage, rule=k, entry_utc=utc(t["at"]), exit_utc=utc(t["closed"]), **t)
            for stage, cohort in [
                ("development", rows),
                ("May holdout", {k: [p] for k, p in hold.items()}),
            ]
            for k, ps in cohort.items()
            for t in records(ps)
        ],
    )
    export(
        "checkpoint",
        [
            dict(
                sample=stage,
                symbol=i[1],
                signal_utc=utc(i[0]),
                rule=k,
                net=t["net"],
                exit_second=t["closed"] - t["signal"],
                reason=t["reason"],
                best_r=t["best_r"],
                adverse_r=t["adverse_r"],
            )
            for stage, keys, methods in [
                ("development", affected, groups),
                ("May holdout", hold_keys, may),
            ]
            for i in keys
            for k in methods
            if (t := methods[k].get(i))
        ],
    )
    print("\n".join(lines))


if __name__ == "__main__":
    main()
