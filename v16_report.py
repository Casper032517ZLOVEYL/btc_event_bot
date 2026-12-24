"""Generate the V16 report from locked results. No model selection or wallet access."""

import csv, json
from collections import Counter
from statistics import median
from math import isclose
from . import v16_replay as v
from .v14_report import utc, number, ensure
from .v14_policy import CHECKEXIT

LABELS = {"v11": "V11 hourly", "raw": "Rebound without cost filter", "v16": "V16 rebound + cost filter"}
REASONS = {
    "延长前净收益不足": "30-minute net check",
    "资金费前退出": "Pre-funding",
    "移动保护": "Trailing protection",
    "持仓超时": "Timeout",
    "趋势反转": "Reversal",
    "止损": "Stop",
    "风险暂停": "Risk pause",
}


def reconcile(item, k):
    for block in [item["full"], *item["blocks"]]:
        ts = block["records"]
        m = block["metrics"]
        ensure(len({(t["signal"], t["symbol"]) for t in ts}) == len(ts))
        ensure(m["signals"] == len(ts) + sum(m["skips"].values()))
        ensure(m["wins"] == sum(t["net"] > 0 for t in ts))
        for t in ts:
            ensure(t["signal"] % 900 == 0 and 11 < t["at"] - t["signal"] <= 43)
            ensure(t["closed"] <= min(t["signal"] + 14400, (t["signal"] // 28800 + 1) * 28800 - 60))
            if k == "v16":
                ensure(t["room_multiple"] >= v.p.MULTIPLE)
        for field in ("fees", "slippage", "spread", "limit_delta"):
            ensure(isclose(m[field], sum(t[field] for t in ts), abs_tol=1e-7))


def load(path, period):
    obj = json.loads(path.read_text())
    v.verify(obj, period)
    for k, item in obj["results"].items():
        reconcile(item, k)
    return obj


def coverage(m):
    n = v.efficiency(m)
    return number(n, ".2f") + ("×" if n is not None else "")


def table(rows):
    lines = [
        "| Strategy | Signals | Wins / fills | Win % | Gross | Costs | Gross / costs | Net | Net / fill | 2× net (fills) | 3× net (fills) | Drawdown |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in LABELS:
        if k not in rows:
            continue
        m = rows[k]["full"]["metrics"]
        lines.append(
            f"| {LABELS[k]} | {m['signals']} | {m['wins']} / {m['trades']} | {number(m['win_rate'],'.1%')} | {m['gross']:+.3f} | {m['gross']-m['net']:.3f} | {coverage(m)} | {m['net']:+.3f} | {number(m['avg_net'],'+.3f')} | {m['stress_net']:+.3f} ({m['stress_trades']}) | {m['triple_net']:+.3f} ({m['triple_trades']}) | {m['drawdown']:.2%} |"
        )
    lines.extend(
        [
            "",
            "| Strategy | First block | Second | Third | PF | Payoff | Non-overlapping periods | Net excluding best day |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for k in LABELS:
        if k not in rows:
            continue
        row = rows[k]
        m = row["full"]["metrics"]
        z = [x["metrics"]["net"] for x in row["blocks"]]
        lines.append(
            f"| {LABELS[k]} | {z[0]:+.3f} | {z[1]:+.3f} | {z[2]:+.3f} | {number(m['pf'])} | {number(m['payoff'])} | {m['clusters']} | {v.r.summarize(row['full']['records'])['without_best_day']:+.3f} |"
        )
    return lines


def breakdown(panel):
    ts = panel["records"]
    m = panel["metrics"]
    exits = Counter(t["reason"] for t in ts)
    lines = ["| V16 exit | Fills | Net USDT |", "|---|---:|---:|"]
    for k, n in exits.most_common():
        net = sum(t["net"] for t in ts if t["reason"] == k)
        lines.append(f"| {REASONS.get(k,k)} | {n} | {net:+.3f} |")
    return lines + [
        "",
        f"V16 costs comprise fees of {m['fees']:.3f}, spread of {m['spread']:.3f}, price shortfall of {m['slippage']:.3f} and a signed limit adjustment of {m['limit_delta']:+.3f}. The model adds the signed adjustment to gross and subtracts the other components.",
    ]


def development(dev):
    raw = dev["results"]["raw"]["full"]["records"]
    passing = [x for x in raw if x["room_multiple"] >= v.p.MULTIPLE]
    missed = [x for x in raw if x["room_multiple"] < v.p.MULTIPLE]
    with (v.OUT / "OKX-V16-checkpoints.csv").open() as f:
        reviews = [x for x in csv.DictReader(f) if x["rule"] == "v16"]
    closed = [t for t in dev["results"]["v16"]["full"]["records"] if t["reason"] == CHECKEXIT]
    ensure(len(reviews) == len(closed))
    ensure(
        all(
            x["symbol"] == t["symbol"]
            and x["signal_utc"] == utc(t["signal"])
            and float(x["net"]) == t["net"]
            for x, t in zip(reviews, closed)
        )
    )
    never = sum(int(x["seconds_positive"]) == 0 for x in reviews)
    return [
        f"Among the {len(raw)} fills in the unfiltered replay, the {len(passing)} meeting the room threshold produced {sum(x['net'] for x in passing):+.3f} USDT. The {len(missed)} below it produced {sum(x['net'] for x in missed):+.3f} USDT. These are groups within one replay. Reapplying portfolio limits after removing entries changes the set of fills and their sizes.",
        "",
        f"Of {len(reviews)} V16 positions closed at the 30-minute review, {never} never showed a positive modeled exit after costs. Median best modeled net through the review was {median(float(x['best_mark_after_cost']) for x in reviews):+.3f} USDT. This is a retrospective mark using one-second asks, existing partial exits and exit fees. It makes no assumption that the best point was tradable or predictable.",
    ]


def export(dev, hold):
    fields = "period rule symbol signal_utc entry_utc exit_utc qty lev entry room_multiple gross fees slippage spread limit_delta net reason".split()
    with (v.OUT / "OKX-V16-fills.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for name, x in (("development", dev), ("historical", hold)):
            for k, case in x["results"].items():
                for t in case["full"]["records"]:
                    writer.writerow(
                        dict(
                            t,
                            period=name,
                            rule=k,
                            signal_utc=utc(t["signal"]),
                            entry_utc=utc(t["at"]),
                            exit_utc=utc(t["closed"]),
                            reason=REASONS.get(t["reason"], t["reason"]),
                        )
                    )


def main():
    dev, hold = load(v.DEVELOPMENT, v.DEV), load(v.HOLDOUT, v.TEST)
    outcome = (
        "Failed historical acceptance"
        if dev["issues"] or hold["issues"]
        else "Historical checks passed, forward evidence pending"
    )
    lines = [
        "# V16 · Short entries after a failed rebound",
        "",
        f"**{outcome}.** No simulated wallet replacement. Every portfolio uses an independent 1,000 USDT start. All results are simulations in USDT. Dates are UTC.",
        "",
        "The signal checks every 15 minutes for a short-term rebound that turns down while price remains below its level four hours ago. It requires the existing liquidity and flow confirmations. It compares the smaller of available downside to the recent low and a typical half-hour range with three times estimated round-trip costs. It deducts any downward move before submission. Distance to a low is a measure of available space. It cannot establish that price will fall.",
        "",
        "## Release decision",
        "",
        "The 42-day development screen requires 60 fills, 40 separate exposure periods, two profitable blocks, profit without the best block, positive gross and net, positive double-cost net, higher net and no worse worst-block drawdown than V11. Compare realized gross per unit cost in both datasets. The development control reproduced the archived V11 metrics and fills exactly.",
        "",
        "Independent requirements include positive gross, net, double-cost net and net without the best day, higher net than V11, two profitable subperiods, 300 out-of-sample fills, 50% wins, payoff of 1.5 or more, PF above 1.3, drawdown below 8%, and no integrity or liquidation flags. Separate nine-day forward and three-day blind checks are outstanding.",
        "",
        "The earlier historical block was excluded from strategy development. Its monthly candle file was already stored locally, but V15 used dates from November 25 onward. Only endpoint availability was checked for November 12 before the rule was fixed. This is a historical replication, not forward performance.",
    ]
    for name, obj in (
        ("Independent history · November 8–16, 2025 · three 3-day blocks", hold),
        ("Development · November 5 to December 16, 2026 · three 14-day blocks", dev),
    ):
        a = obj["audit"]
        lines.extend(
            [
                "",
                "## " + name,
                "",
                f"The scanner covered all 12 contracts. The audit used {a['books']} instrument-days of L2 and {a['flows']} instrument-days of trade data, reconciling {a['volume_bins']:,} five-minute volume totals. Archives were required only for possible setups. The continuous run supplies the headline metrics. Block replays restart independently and add no new observations.",
                "",
                *table(obj["results"]),
                "",
                *breakdown(obj["results"]["v16"]["full"]),
            ]
        )
    lines.extend(
        [
            "",
            "### Cost filter and checkpoint attribution",
            "",
            *development(dev),
            "",
            "## Reproduction and limitations",
            "",
            "Market data comes from [OKX historical data](https://www.okx.com/historical-data) and public mark-price candles. The model uses frozen instrument specifications, leverage tiers, 0.05% fees per side and 0.01% adverse slippage before tick rounding. It checks actual depth and waits for a limit-price cross. Queue position and account-specific fees are unknown. Costs at 2× and 3× include rematching and resizing, so fills can differ.",
            "",
            "V11 stop distance, portfolio risk limits, sizing, loss pauses, trailing protection, 30-minute net review, funding exit and four-hour maximum remain in force. The review clock starts at the signal. All fills use later quotes.",
            "",
            "Use `python3 -B -m btc_event_bot.v16_report` to rebuild these tables from the locked outputs. The fills CSV excludes repeated subperiod results. The checkpoint CSV contains only development diagnostics.",
        ]
    )
    export(dev, hold)
    (v.OUT / "OKX-V16-report.md").write_text("\n".join(lines) + "\n")
    print(outcome)


if __name__ == "__main__":
    main()
