"""Compare precommitted runs. Match fills by instrument and signal hour, not exit time."""

import csv, json
from datetime import datetime, timezone
from math import isclose, isfinite
import numpy as np
from . import v13_replay as r
from .v13_replay import DAY, OUT, PLAN, OUTPUT, summarize
from .v13_policy import STATES

NAMES = {"up": "上涨", "range": "震荡", "down": "下跌", "filtered": "加过滤", "base": "原版"}
BOTH = ("base", "filtered")


def date(t, fmt="%m-%d"):
    return datetime.fromtimestamp(t, timezone.utc).strftime(fmt)


def text(x, fmt=".2f"):
    return "—" if x is None else format(x, fmt)


def require(ok):
    if not ok:
        raise ValueError("Report consistency failure")


def fills(panel, k):
    return panel[k]["records"]


def matching(panel):
    a, b = ({(t["symbol"], t["signal_time"]): t for t in fills(panel, k)} for k in BOTH)
    require(len(a) == len(fills(panel, "base")) and len(b) == len(fills(panel, "filtered")))
    removed = [a[i] for i in sorted(a.keys() - b.keys())]
    added = [b[i] for i in sorted(b.keys() - a.keys())]
    common = a.keys() & b.keys()
    changes = sum(b[i]["net"] - a[i]["net"] for i in sorted(common))
    delta = sum(t["net"] for t in added) - sum(t["net"] for t in removed) + changes
    require(
        isclose(
            delta, panel["filtered"]["metrics"]["net"] - panel["base"]["metrics"]["net"], abs_tol=1e-7
        )
    )
    return removed, added, len(common), changes


def review(panel):
    a, b = panel["start"], panel["end"]
    require(sum(panel["hours"].values()) == 1008 and b - a == 42 * DAY)
    for k in BOTH:
        obj = panel[k]
        ts = fills(panel, k)
        m = obj["metrics"]
        require(m["signals"] == sum(obj["signals_by_state"].values()) and m["trades"] == len(ts))
        require(
            len(obj["windows"]) == 3
            and all(
                (w["start"], w["end"]) == (a + i * 14 * DAY, a + (i + 1) * 14 * DAY)
                for i, w in enumerate(obj["windows"])
            )
        )
        for t in ts:
            require(
                a <= t["signal_time"] < t["at"] < t["closed"] < b
                and t["side"] == -1
                and t["state"] in STATES
            )
            require(
                isclose(
                    t["net"],
                    t["gross"] - t["fees"] - t["spread"] + t["limit_delta"] - t["slippage"],
                    abs_tol=1e-7,
                )
            )
            if k == "filtered":
                require(t["state"] == "down" or (t["state"] == "range" and t["relative"] > 0))
        for state in STATES:
            require(obj["states"][state] == summarize([t for t in ts if t["state"] == state]))
        for field in ("net", "gross", "fees"):
            require(isclose(sum(t[field] for t in ts), m[field], abs_tol=1e-7))
        for field in ("drawdown", "stress_net", "triple_net"):
            require(isfinite(m[field]))
    matching(panel)


def weekly(records, a, b):
    return [sum(x["net"] for x in records if l <= x["at"] < l + 7 * DAY) for l in range(a, b, 7 * DAY)]


def uncertainty(records, a, b):
    # Both strategies see the same fixed weekly blocks, including no-trade weeks.
    matrix = np.array([weekly(records[k], a, b) for k in BOTH])
    if not matrix.shape[1] or (b - a) % (7 * DAY) or not np.isfinite(matrix).all():
        raise ValueError("Invalid paired weeks")
    rng = np.random.default_rng(130013)
    idx = rng.integers(matrix.shape[1], size=(20000, matrix.shape[1]))
    sums = matrix[:, idx].sum(axis=-1)
    delta = sums[1] - sums[0]
    return (
        np.quantile(delta, [0.025, 0.975]),
        int((matrix[1] > matrix[0]).sum()),
        int((matrix[1] < matrix[0]).sum()),
        matrix.shape[1],
    )


def overall(panels, k):
    stats = [x[k]["metrics"] for x in panels]
    records = [t for x in panels for t in fills(x, k)]
    return dict(
        summarize(records),
        signals=sum(x["signals"] for x in stats),
        clusters=sum(x["clusters"] for x in stats),
        stress=sum(x["stress_net"] for x in stats),
        triple=sum(x["triple_net"] for x in stats),
        worst=max(x["drawdown"] for x in stats),
        fees=sum(x["fees"] for x in stats),
    )


def row(label, panels, k):
    x = overall(panels, k)
    return f"| {label} | {NAMES[k]} | {x['signals']} | {x['wins']}/{x['trades']} | {text(x['rate'],'.2%')} | {x['gross']:+.2f} | {x['net']:+.2f} | {text(x['pf'])} | {text(x['payoff'])} | {x['stress']:+.2f} | {x['triple']:+.2f} | {x['worst']:.2%} |"


def main():
    r.frozen()
    x = json.loads(OUTPUT.read_text())
    panels = x["panels"]
    require(
        x["plan"] == PLAN
        and x["issues"] == r.issues(panels)
        and not x["formal"]
        and not x["wallet_changed"]
    )
    for p in panels:
        review(p)
    audit = panels[0]["audit"]
    names = [date(p["start"]) + " 至 " + date(p["end"] - 1) for p in panels]
    records = {k: [t for p in panels for t in fills(p, k)] for k in BOTH}
    baseline, candidate = (overall(panels, k) for k in BOTH)
    interval, better, worse, weeks = uncertainty(records, panels[0]["start"], panels[-1]["end"])
    history = "未通过历史初筛" if x["issues"] else "历史初筛通过，尚未完成正式验收"
    reasons = "、".join(x["issues"]) or "需要独立样本外与冻结后的验证"
    lines = [
        "# V11 低频做空 · 市场状态过滤复核",
        "",
        "**保留原模拟账本。** " + reasons + "。",
        "",
        "## 结果",
        "",
        "所有金额均为 USDT。2026 年 UTC，12 个主流币 USDT 永续。每段独立用 1,000 USDT 起步，三段相加不代表一个连续复利账户。总回撤栏取三段最差值。PF 为盈利交易总额与亏损交易总额绝对值之比。盈亏比为平均盈利除以平均亏损的绝对值。",
        "",
        "| 期间 | 方案 | 信号 | 盈利/成交 | 胜率 | 毛收益 | 净收益 | PF | 盈亏比 | 双倍成本净额 | 三倍成本净额 | 最大回撤 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, p in zip(names, panels):
        lines += [row(name, [p], k) for k in BOTH]
    lines += [row("三段合计", panels, k) for k in BOTH]
    lines += [
        "",
        f"过滤后总净额相对原版变化 {candidate['net']-baseline['net']:+.2f}。过滤后共 {candidate['clusters']} 个互不重叠的持仓时段，手续费 {candidate['fees']:.2f}，价差、限价偏差和滑点等合计 {candidate['gross']-candidate['net']-candidate['fees']:.2f}。双倍和三倍成本都重新撮合，因此成交数可能变化。",
        "",
        "## 行情持续性",
        "",
        "每次决策只看 BTC 已收盘的 24 根小时线。净位移除以路径长度达到 0.30 算上涨，低于或等于 −0.30 算下跌，其余算震荡。上涨跳过做空，下跌沿用 V11，震荡仅保留过去 4 小时弱于其余币种中位数的标的。下表按入场时状态拆分同一个模拟账户，不为每类行情额外分配本金。",
        "",
        "| 行情 | 小时 | 方案 | 信号 | 盈利/成交 | 胜率 | 首段净额 | 第二段净额 | 第三段净额 | 总净额 | 剔除最佳日 |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for state in STATES:
        hours = sum(p["hours"].get(state, 0) for p in panels)
        for k in BOTH:
            s = summarize([t for t in records[k] if t["state"] == state])
            signals = sum(p[k]["signals_by_state"].get(state, 0) for p in panels)
            amounts = " | ".join(f"{p[k]['states'][state]['net']:+.2f}" for p in panels)
            lines.append(
                f"| {NAMES[state]} | {hours} | {NAMES[k]} | {signals} | {s['wins']}/{s['trades']} | {text(s['rate'],'.2%')} | {amounts} | {s['net']:+.2f} | {s['without_best_day']:+.2f} |"
            )
    lines += [
        "",
        "## 同一信号的成交对照",
        "",
        "以币种和信号整点配对。持仓占用、冷却和余额变化都可能影响后续交易。少做一笔的收益影响等于该笔原净额取反。",
        "",
        "| 期间 | 共同成交 | 共同单净额差 | 仅原版笔数 | 仅原版净额 | 仅过滤版笔数 | 仅过滤版净额 | 合计净额差 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for p, n in zip(panels, names):
        removed, added, count, impact = matching(p)
        lines.append(
            f"| {n} | {count} | {impact:+.3f} | {len(removed)} | {summarize(removed)['net']:+.3f} | {len(added)} | {summarize(added)['net']:+.3f} | {p['filtered']['metrics']['net']-p['base']['metrics']['net']:+.3f} |"
        )
    lines += [
        "",
        f"按开仓时间分成 {weeks} 个不重叠的 7 天区间，加过滤后 {better} 周更好、{worse} 周更差、{weeks-better-worse} 周打平。对原版与过滤版按周配对重抽 20,000 次，三段总净额差的 95% 百分位区间为 {interval[0]:+.2f} 至 {interval[1]:+.2f} USDT。空仓周也计入。周与周之间可能相关，此项仅用于描述样本波动，不参与选参或收益验收。",
        "",
        "## 九个 14 天窗口",
        "",
        "下表每窗重置本金、持仓和冷却状态，排除可能跨窗的信号。它用于检验盈亏的时间分布，数值可能与整段回放不同。",
        "",
        "| 区间 | 原版成交 | 原版净额 | 过滤后成交 | 过滤后净额 | 过滤后双倍成本净额 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for p in panels:
        for a, b in zip(p["base"]["windows"], p["filtered"]["windows"]):
            lines.append(
                f"| {date(a['start'])} 至 {date(a['end']-1)} | {a['trades']} | {a['net']:+.2f} | {b['trades']} | {b['net']:+.2f} | {b['stress_net']:+.2f} |"
            )
    lines += [
        "",
        "## 集中度",
        "",
        "以下只用于检查收益依赖程度，不据此删除交易或更换币种。",
        "",
        "| 方案 | 最佳日 | 去最佳日净额 | 最佳币种 | 去最佳币种净额 | 去最佳 42 天净额 |",
        "|---|---|---:|---|---:|---:|",
    ]
    for k in BOTH:
        ts = records[k]
        if not ts:
            continue
        days = {date(t["at"]) for t in ts}
        coins = {t["symbol"] for t in ts}
        daily = {key: sum(t["net"] for t in ts if date(t["at"]) == key) for key in sorted(days)}
        asset = {key: sum(t["net"] for t in ts if t["symbol"] == key) for key in sorted(coins)}
        net = sum(daily.values())
        lines.append(
            f"| {NAMES[k]} | {max(daily,key=daily.get)} | {net-max(daily.values()):+.2f} | {max(asset,key=asset.get)} | {net-max(asset.values()):+.2f} | {net-max(p[k]['metrics']['net'] for p in panels):+.2f} |"
        )
    lines += [
        "",
        "## 覆盖和限制",
        "",
        f"首段共扫描 {audit['hours']:,} 个币种整点，{audit['short_shapes']} 次回踩做空形态，{audit['pressure']} 次主动成交通过预筛。核对 {audit['flow']} 个合约日的成交文件和 {audit['books']} 个合约日的真实 L2 盘口。盘口断连跳过 {audit['disconnected']} 次。按信号时点拉取，未填补无信号日。资金费已核对 {audit['funding_dates']} 个结算时点，沿用原策略在资金费前至少 60 秒退出。",
        "",
        "数据来自 [OKX 历史行情](https://www.okx.com/historical-data)。新增盘口用于独立核对执行，五分钟线曾用于早期研究。沿用历史项目合约规格与模拟费率。整点扫描沿用 V11 首个参照区间热身限制，11 月 5 日首个整点无前置观察，跳过。旧两段对照分别逐笔复现原始 12 笔和 20 笔记录。",
        "",
        f"三段结果均为历史模拟。{history}，未开始冻结后 9 天前瞻和后续 3 天盲测。不能计入正式 300 笔样本外要求，未向账户提交订单。",
        "",
        f"实验计划 SHA-256 `{PLAN}`",
        "",
    ]
    (OUT / "OKX-V13-report.md").write_text("\n".join(lines))
    rows = []
    for k in BOTH:
        for t in records[k]:
            rows.append(
                dict(
                    variant=k,
                    regime=NAMES[t["state"]],
                    entry_utc=date(t["at"], "%Y-%m-%d %H:%M:%S"),
                    exit_utc=date(t["closed"], "%Y-%m-%d %H:%M:%S"),
                    **t,
                )
            )
    with (OUT / "OKX-V13-fills.csv").open("w", encoding="utf-8-sig", newline="") as file:
        table = csv.DictWriter(file, fieldnames=list(rows[0]))
        table.writeheader()
        table.writerows(rows)
    print("\n".join(lines))


if __name__ == "__main__":
    main()
