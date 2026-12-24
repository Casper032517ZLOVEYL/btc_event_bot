"""Readable V7 report. Development, holdout and forward fills are kept separate."""

from datetime import datetime, timezone
from math import isclose
from .v7_policy import STYLES
from .v4_report import number
from .v34_data import START, END, DAY


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def audit(m, records):
    if len(records) != m["trades"] or sum(r["net"] > 0 for r in records) != m["wins"]:
        raise ValueError("Record count mismatch")
    for r in records:
        pnl = r["gross"] - r["spread"] + r["limit_delta"] - r["slippage"] - r["fees"]
        if not isclose(pnl, r["net"], abs_tol=1e-8):
            raise ValueError("Invalid V7 attribution")
        if not (1 <= r["lev"] <= 10 and r["at"] < r["closed"] <= (r["at"] // 28800 + 1) * 28800 - 60):
            raise ValueError("Invalid timing or leverage")
    for key in ("net", "fees", "gross", "spread", "limit_delta", "slippage"):
        if not isclose(sum(r[key] for r in records), m[key], abs_tol=1e-8):
            raise ValueError("V7 reconciliation mismatch")


def table(title):
    return [
        "",
        title,
        "",
        "| 组合 | 成交 | 盈利笔数 | 净收益 | 双倍成本净收益 | 未筛选净收益 | PF | 平均盈亏比 | 回撤 | 结果 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]


def row(name, m, note):
    return (
        "| "
        + " | ".join(
            [
                name,
                str(m["trades"]),
                str(m["wins"]),
                number(m["net"]),
                number(m["stress_net"]),
                number(m["reference"]["net"]),
                number(m["pf"]),
                number(m["payoff"]),
                number(m["drawdown"], True),
                note,
            ]
        )
        + " |"
    )


def publish(path, h):
    d = h["development"]
    long = h["long"]
    stage = {
        "incomplete_history": "部分行情诊断，不能切换钱包",
        "rejected_in_selection": "未通过选型",
        "needs_fresh_blind_test": "历史验证通过，等待独立盲测",
        "rejected_in_validation": "未通过留出验证",
        "rejected_in_blind_test": "未通过独立盲测",
        "paper_started": "已启动新模拟账本",
    }[h["stage"]]
    lines = [
        f"# OKX V7 · {stage}",
        "",
        "已启用独立 1,000 USDT 模拟账本。" if h["wallet_changed"] else "没有切换或清空原模拟钱包。",
        "全部数字均来自模拟，金额单位为 USDT，时间为 UTC。每组从 1,000 USDT 独立起算。不同候选可能重复使用相同交易，不可累加。",
        "",
        f"22 个标的的共同数据起点为 {stamp(long['first'])}。截至 {stamp(END)} 的可用档案跨度为 {(END-long['first'])/DAY:g} 天，包含末尾 28 天逐秒盘口。",
        f"长历史初筛使用 {sum(s['bars'] for s in long['audit'].values()):,} 根五分钟线，结束于 {stamp(START)} 之前。"
        "仅在已有上一期结算费率时才启用资金费信号。",
        "11 月 19 日至 12 月 7 日以 13 / 3 / 3 天划分训练、校准、选型，信号数为 "
        + " / ".join(map(str, d["counts"]))
        + "。选型收益参与了策略选择，不能视作独立验证。",
    ]
    if "overall" in h:
        m = h["overall"]
        base = m["reference"]
        audit(m, h["records"])
        lines += [
            "",
            "## 验收依据",
            "",
            f"冻结模型在留出期选出 {m['scored']} 个信号，未成交 {m['skips'].get('unfilled',0)} 个，"
            f"风控拦截 {m['skips'].get('risk',0)} 个，仓位不足 {m['skips'].get('size',0)} 个。"
            f"成交 {m['trades']} 笔，合并重叠持仓后为 {m['clusters']} 段。",
            "",
            f"毛收益 {m['gross']:+.4f}，手续费 {m['fees']:.4f}，点差 {m['spread']:.4f}，"
            f"滑点及其他成交价差 {m['slippage']-m['limit_delta']:.4f}，扣费后 {m['net']:+.4f}。",
            f"未筛选基准成交 {base['trades']} 笔，平均每笔 {number(base['avg_net'])}。"
            f"模型筛选后平均每笔 {number(m['avg_net'])}。",
            "",
            "| 指标 | 验收目标 | 实际 |",
            "|---|---:|---:|",
            f"| 样本外成交 | ≥ 300 | {m['trades']} |",
            f"| 胜率 | ≥ 50% | {number(m['win_rate'],True)} |",
            f"| 平均盈亏比 | ≥ 1.5 | {number(m['payoff'])} |",
            f"| 盈利因子 | > 1.3 | {number(m['pf'])} |",
            f"| 最大回撤 | < 8% | {number(m['drawdown'],True)} |",
            f"| 双倍成本净收益 | > 0 | {m['stress_net']:+.2f} |",
            f"| 潜在模拟强平次数 | 0 | {m['flags'].get('possible_liquidation',0)} |",
        ]
        if not h["independent_blind_test"]:
            lines += ["", "尚未执行新增三天数据的前瞻盲测。"]
        lines += table("## 九天留出与走步验证")
        lines.append(row("冻结模型汇总", h["overall"], "通过" if h["historical_passed"] else "未通过"))
        for window in h["windows"]:
            for k, title in (("fixed", "固定"), ("expanding", "滚动")):
                lines.append(row(stamp(window["start"])[:10] + title, window[k], "留出"))
        if h.get("blind_metrics"):
            lines.append(row("独立三日前瞻", h["blind_metrics"], stage))
        lines += [
            "",
            "## 留出期逐笔模拟记录",
            "",
            "| 入场时间 | 标的 | 方向 | 杠杆 | 退出方式 | 净收益 |",
            "|---|---|---|---:|---|---:|",
        ]
        for r in h["records"]:
            lines.append(
                f"| {stamp(r['at'])} | {r['symbol']} | {'多' if r['side']==1 else '空'} | {r['lev']} | {r['reason']} | {r['net']:+.4f} |"
            )
        stats = [*h["audit"].values(), *h["test_audit"].values()]
        lines += [
            "",
            f"逐秒盘口有 {sum(s['stale'] for s in stats):,} 个标的秒报价失效，其中 "
            f"{sum(s['stale_with_trades'] for s in stats)} 个标的秒存在主动成交。未补造缺失盘口。",
        ]
    else:
        lines += ["未做最后 9 天的留出收益验证，未进入独立前瞻盲测。"]
    if d["choice"]:
        sample = d["results"][d["choice"]]
        m = sample["selection"]
        records = sample["records"]
        lines += [
            "",
            "## 选型段排名第一的组合",
            "",
            f"`{d['choice']}` 录得 {m['trades']} 笔，合计净收益 {m['net']:+.4f}，"
            f"相对未筛选组合多 {m['net']-m['reference']['net']:.4f}。双倍手续费与滑点下为 {m['stress_net']:+.4f}。",
            f"合并重叠持仓后共有 {m['clusters']} 段，每段仍可能受相同市场因素影响。",
            "",
            "| 入场 | 标的 | 方向 | 杠杆 | 平仓 | 净收益 |",
            "|---|---|---|---:|---|---:|",
        ]
        for r in records:
            lines.append(
                f"| {stamp(r['at'])} | {r['symbol']} | {'多' if r['side']==1 else '空'} | {r['lev']} | {r['reason']} | {r['net']:+.4f} |"
            )
    lines += table("## 全部候选 · 选型段")
    for tag, r in d["results"].items():
        audit(r["selection"], r["records"])
        lines.append(row(tag, r["selection"], r["status"]))
    lines += [
        "",
        "PF 或平均盈亏比无分母时显示为 —。无交易的 0 收益不代表盈利。未筛选基准使用相同信号池、市场状态、时限、成交方式和组合风控。",
        "",
        "## 长历史方向筛选",
        "",
        "用下一根完整五分钟结束后的开盘价作为起点，测量随后半小时的方向变化。这里不模拟成交，1 bp 为 0.01%。",
        "",
        "| 资产 | 信号 | 机会 | 平均方向收益 bp | 正收益段 / 有样本段 | 初筛 |",
        "|---|---|---:|---:|---:|---|",
    ]
    for key, r in long["rows"].items():
        asset, style = key.split("-")
        w = r["windows"]
        lines.append(
            f"| {'币种' if asset=='coin' else '美股及 ETF'} | {STYLES[int(style)]} | {r['n']} | {number(r['mean_bp'])} | "
            f"{sum(x['sum_bp']>0 for x in w)} / {sum(x['n']>0 for x in w)} | {'通过' if r['passed'] else '淘汰'} |"
        )
    lines += [
        "",
        "## 训练段 · 逐秒成交回放",
        "",
        "| 执行与最长分钟 | 信号 | 成交 | 毛收益 | 手续费 | 净收益 | 进入正式池 |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for tag, g in d["groups"].items():
        for name, r in g["raw"].items():
            asset, style = name.split("-")
            lines.append(
                f"| {tag} | {asset} · {STYLES[int(style)]} | {r['trades']} | {r['gross']:.2f} | {r['fees']:.2f} | {r['net']:.2f} | {'是' if r['admitted'] else '否'} |"
            )
    lines += [
        "",
        "模拟使用公开币安首档杠杆上限和 OKX 行情、面值与最小手数，未查询个人账户。"
        "以可见首档限制入场数量，退出按报价加不利滑点计算，无法复原真实排队和全部市场冲击。资金费前退出，跨结算异常拒绝。"
        "研究不含真实订单或真实资金。",
        "",
        f"[逐笔数据]({path.name}) · [固定方案](../btc_event_bot/OKX_V7_PLAN.md) · [OKX 行情文档](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-candlesticks-history)",
        "",
    ]
    path.with_suffix(".md").write_text("\n".join(lines), encoding="utf8")
