"""Reconcile the two locked runs and export the paired trade audit without replaying them."""

import csv, json, time
from . import v15_replay as v, v15_execution
from .v14_report import utc, records, index, number, ensure
from .v15_data import OUT, COINS
from .v14_policy import CHECKEXIT
from .swap_paper import FEE, SLIP

LABELS = dict(
    v11="V11 · 30 min",
    fixed60="60 min only",
    confirmed30="Stronger entry · 30 min",
    combined="V15 · stronger entry + 60 min",
)
TRANSLATE = {
    "不足60笔": "Under 60 development fills",
    "独立时段不足": "Under 40 separate exposure periods",
    "盈利分段不足": "Fewer than two profitable blocks",
    "含费亏损或持平": "Nonpositive net",
    "双倍成本未盈利": "Double cost did not pass",
    "依赖最佳分段": "Nonpositive without best block",
    "数据或风控异常": "Risk or data issue",
}


def load():
    dev = json.loads(v.DEV.read_text())
    test = json.loads(v.TEST.read_text())
    v.verify_dev(dev)
    v.verify_test(test)
    return dev, test


def save(name, rows):
    if not rows:
        return
    with (OUT / f"OKX-V15-{name}.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


def checkpoints(segment, ps):
    all_rows = {k: index(ps[k]) for k in v.CASES}
    pairs = []
    for key, t in sorted(all_rows["v11"].items()):
        if t["reason"] != CHECKEXIT or t["closed"] != t["signal"] + 1800:
            continue
        new = all_rows["fixed60"].get(key)
        if new:
            ensure(t["entry"] == new["entry"] and t["at"] == new["at"])
        pairs.append(
            dict(
                period=segment,
                signal_utc=utc(t["signal"]),
                symbol=t["symbol"],
                net30=t["net"],
                net60=new["net"] if new else None,
                delta=new["net"] - t["net"] if new else None,
                minutes60=(new["closed"] - t["signal"]) / 60 if new else None,
                exit60=new["reason"] if new else None,
                same_quantity=new["qty"] == t["qty"] if new else None,
                filled_with_stricter_entry=key in all_rows["confirmed30"],
            )
        )
    return pairs


def attribution(segment, ps):
    rows = checkpoints(segment, ps)
    paired = [x for x in rows if x["delta"] is not None]
    initial = index(ps["v11"])
    strict = index(ps["confirmed30"])
    removed = [t for k, t in initial.items() if k not in strict]
    effect = sum(x["delta"] for x in paired)
    wins = sum(x["net60"] > 0 for x in paired)
    worse = sum(x["delta"] < 0 for x in paired)
    same = sum(x["same_quantity"] for x in paired)
    gained = sum(k not in initial for k in strict)
    funding = sum(x["exit60"] == "资金费前退出" for x in paired)
    return [
        f"V11 closed {len(rows)} losing or flat positions at minute 30. Of {len(paired)} matched entries, {wins} finished positive under the 60-minute check, {worse} did worse and {funding} exited ahead of funding. Paired net change was **{effect:+.3f} USDT**. Quantity matched on {same} pairs.",
        "",
        f"At the same 30-minute checkpoint, the stronger entry rule dropped {len(removed)} V11 fills worth {sum(t['net'] for t in removed):+.3f} USDT in aggregate and added {gained}. Portfolio sizing and timing can affect other trades.",
    ], rows


def table(ps):
    lines = [
        "| Rule | Signals | Wins/fills | Win % | Gross | Net | Payoff | PF | 2× net (fills) | 3× net (fills) | Worst DD |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in v.CASES:
        stats = v.r.summarize(records(ps[k]))
        ms = [p["metrics"] for p in ps[k]]

        def total(key):
            return sum(m[key] for m in ms)

        lines.append(
            f"| {LABELS[k]} | {total('signals')} | {stats['wins']}/{stats['trades']} | {number(stats['rate'],'.1%')} | {stats['gross']:+.3f} | {stats['net']:+.3f} | {number(stats['payoff'])} | {number(stats['pf'])} | {total('stress_net'):+.3f} ({total('stress_trades')}) | {total('triple_net'):+.3f} ({total('triple_trades')}) | {max(m['drawdown'] for m in ms):.2%} |"
        )
    return lines


def consistency(ps, weekly):
    lines = [
        "| Rule | Period 1 | Period 2 | Period 3 | Total excluding best period | Full run excluding best day |",
        "|---|---:|---:|---:|---:|",
    ]
    for k in v.CASES:
        ms = ps[k][0]["weeks"] if weekly else [p["metrics"] for p in ps[k]]
        x = [m["net"] for m in ms]
        s = v.r.summarize(records(ps[k]))
        lines.append(
            f"| {LABELS[k]} | {x[0]:+.3f} | {x[1]:+.3f} | {x[2]:+.3f} | {sum(x)-max(x):+.3f} | {s['without_best_day']:+.3f} |"
        )
    return lines


def execution(ps):
    lines = [
        "| Rule | Fill rate | Unfilled | Other skips | Fees | Spread | Price shortfall | Limit adjustment |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in v.CASES:
        ms = [p["metrics"] for p in ps[k]]

        def total(key):
            return sum(m[key] for m in ms)

        signals = total("signals")
        unfilled = sum(m["skips"].get("unfilled", 0) for m in ms)
        fraction = total("trades") / signals if signals else None
        lines.append(
            f"| {LABELS[k]} | {number(fraction,'.1%')} | {unfilled} | {signals-total('trades')-unfilled} | {total('fees'):.3f} | {total('spread'):.3f} | {total('slippage'):.3f} | {total('limit_delta'):+.3f} |"
        )
    return lines


def main():
    start = time.monotonic()
    dev, test = load()
    d = dev["results"]
    h = {k: [p] for k, p in test["results"].items()}
    a = test["audit"]
    reasons = v15_execution.audit(dev)
    periods = sum(p["metrics"]["clusters"] for p in d["combined"])
    issues = [TRANSLATE.get(x, x) for x in dev["issues"]]
    status = (
        "Rejected" if issues or test["issues"] else "Historical checks passed, forward checks pending"
    )
    lines = [
        "# V15 · OKX short entry and profit check",
        "",
        "**" + status + ".** The simulated wallet remains unchanged. Amounts in USDT. UTC dates.",
        "",
        "## Release checks",
        "",
        f"- Development produced {sum(p['metrics']['trades'] for p in d['combined'])} fills in {periods} separate exposure periods. Required minimums are 60 and 40.",
        "- Development — " + (", ".join(issues) or "passed") + ".",
        "- Independent history — " + (", ".join(test["issues"]) or "passed") + ".",
        "- The nine-day forward and subsequent three-day blind checks remain outstanding. The earlier archive cannot satisfy them.",
        "",
        "The only release candidate combines the stronger entry with a fixed 60-minute profit check. All other rows are controls. V11 requires positive net at minute 30 to continue. The new entry filter requires at least 60% seller-initiated volume during the 30 seconds ending at confirmation, plus a strictly falling one-minute midpoint. The confirmation is ten seconds after the signal. The checks are timed from the hourly signal, so actual holding times are slightly shorter.",
        "",
        "## Independent history · December 1–21, 2025",
        "",
        f"Scanned {len(COINS)} perpetual contracts and {a['shapes']} setups. {a['pressure']} passed the flow screen and {a['confirmed']} qualified after book confirmation and a subsequent update. Verified {a['books']} instrument-days of actual L2 and {a['flows']} instrument-days of trades against {a['matched']:,} in-range five-minute volume totals. The archive covers relevant opportunities selectively. All candidates use the same inputs.",
        "",
        "Six days of warmup precede the replay. Before freezing the study, December 10 was checked only for endpoint availability. V10 used May 2026 hourly prices in its direction study, so the May V14 book replay is excluded from this test. This calendar block predates development and provides a historical replication. Chronological forward performance remains unknown.",
    ]
    fills = []
    pairs = []
    for key, ps in (("holdout", h), ("development", d)):
        weekly = key == "holdout"
        if not weekly:
            lines.extend(
                [
                    "",
                    "## Development · August 13 through December 16, 2026",
                    "",
                    "V11 and the 60-minute control reproduced the earlier records and metrics exactly. Each 42-day period starts with 1,000 USDT. Totals sum the three runs. Worst drawdown is the largest within one period.",
                ]
            )
        msg, details = attribution(key, ps)
        lines.extend(
            [
                "",
                *table(ps),
                "",
                (
                    "The three weekly replays restart from 1,000 USDT each. Weekly rows do not add to the independent fill count."
                    if weekly
                    else "The three periods begin on August 13, September 24 and November 5."
                ),
                "",
                *consistency(ps, weekly),
                "",
                *msg,
                "",
                *execution(ps),
            ]
        )
        pairs.extend(details)
        for k in v.CASES:
            fills.extend(
                dict(
                    period=key,
                    rule=k,
                    signal_utc=utc(t["signal"]),
                    open_utc=utc(t["at"]),
                    exit_utc=utc(t["closed"]),
                    **t,
                )
                for t in records(ps[k])
            )
    lines.extend(
        [
            "",
            "### Development order matching",
            "",
            "The sell limit sits at the initial ask for up to 30 seconds. A touch alone cannot establish a fill. A bid must cross sufficiently after slippage and rounding. The last column includes risk and sizing checks.",
            "",
            "| Entry | Costs | Bid never reached limit | Reached but insufficient | Entry filter | Missing quotes | Crossed | Filled |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for (k, mult), c in reasons.items():
        lines.append(
            f"| {LABELS[k]} | {mult}× | {c['never_reached']} | {c['insufficient_cross']} | {c['entry_limit']} | {c['quote_gap']} | {c['crossed']} | {c['filled']} |"
        )
    lines.extend(
        [
            "",
            "## Execution and limits",
            "",
            f"Historical OKX updates are reduced to the last observed best quotes and five-level depth before each second boundary. V11 limit fills require price to cross the order and include the original depth limits. Fee assumption {FEE:.3%} per side, adverse slippage parameter {SLIP:.3%} with tick rounding. Double and triple costs rerun the matching and sizing, so trade counts may change. Gross uses contemporaneous midpoints. Net subtracts fees, spread and shortfall, then adds the signed limit adjustment.",
            "",
            "The stop, trailing protection, position limits, pauses, funding cut one minute before settlement, and mark-based liquidation checks stay in force. Instrument specifications and leverage tiers use the frozen research snapshots. Historical queue position and actual fee tier are unknown. All fills are simulated.",
            "",
            f"Development replay took {dev['seconds']:.2f} s. Independent reconstruction and replay took {test['seconds']:.2f} s excluding downloads. Use `python3 -B -m btc_event_bot.v15_report` to refresh this report from saved results.",
            "",
            "Run `python3 -B -m btc_event_bot.v15_fast` for development-only comparisons. It reuses results only when selected signals, source data, period, exit and engine match. The independent test remains locked.",
            "",
            "The archive manifest, source hashes, full results, fill records and checkpoint pairs share the OKX-V15 prefix in this directory.",
        ]
    )
    save("fills", fills)
    save("checkpoints", pairs)
    (OUT / "OKX-V15-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(
        f"{status}. Reconciled {len(fills)} simulated fills across variants in {time.monotonic()-start:.3f}s."
    )


if __name__ == "__main__":
    main()
