"""Standalone review of the locked experiment with per-trade accounting checks."""

from math import isclose
from .v5_policy import STYLES
from .v4_report import number


def verify(dev):
    for key, entry in dev["results"].items():
        stats, rows = entry["selection"], entry["records"]
        if len(rows) != stats["trades"] or sum(x["net"] > 0 for x in rows) != stats["wins"]:
            raise ValueError(f"Count mismatch in {key}")
        for r in rows:
            pnl = r["gross"] - r["spread"] + r["limit_delta"] - r["slippage"] - r["fees"]
            if not isclose(pnl, r["net"], abs_tol=1e-8):
                raise ValueError(f"Trade mismatch in {key}")
        for field in ("net", "gross", "fees", "limit_delta", "spread", "slippage"):
            if not isclose(sum(r[field] for r in rows), stats[field], abs_tol=1e-8):
                raise ValueError(f"Aggregate mismatch in {key}")


def publish(path, report):
    d = report["development"]
    verify(d)
    status = {
        "rejected_in_selection": "选型未通过",
        "rejected_in_validation": "历史验证未通过",
        "needs_fresh_blind_test": "历史验证通过，等待前瞻盲测",
        "rejected_in_blind_test": "前瞻盲测未通过",
        "paper_started": "已启用新模拟账本",
    }
    rows = [v["selection"] for v in d["results"].values() if v["selection"]["trades"]]
    raw = [r for g in d["groups"].values() for r in g["raw"].values()]
    cap = d["capacity"]
    lines = [
        f"# V6 模拟收益验证 · {status[report['stage']]}",
        "",
        "已开启独立模拟钱包。" if report["wallet_changed"] else "原模拟账本保留。未使用真实资金。",
        "",
        "使用 OKX 逐秒盘口、主动成交量和标记价格区间，覆盖 12 个币种及 10 个美股与 ETF 合约。"
        "币安公开首档仅用于限制模拟杠杆与名义价值。未查询账户专属档位，未复原各历史时点的杠杆表。",
        "",
        "2026 年 11 月 19 日至 12 月 7 日按 UTC 分为 13 天训练、3 天校准和 3 天选型，"
        "对应全部六类信号数为 " + " / ".join(map(str, d["counts"])) + "。这些历史数据已用于开发。",
        (
            "12 月 8 日至 16 日的留出收益未评估。"
            if "test_audit" not in report
            else "已进入 9 天历史留出验证。"
        ),
        "",
        "## 选型结果",
        "",
        "，".join(f"{k} {n} 组" for k, n in d["selection_counts"].items()) + "。",
        f"有成交的 {len(rows)} 组中，按中间价计算毛收益为正的有 {sum(r['gross']>0 for r in rows)} 组，"
        f"净收益为正的有 {sum(r['net']>0 for r in rows)} 组。各组合可能共用交易，不能相加。",
        "",
        "每组初始 1,000 USDT。下表仅列有成交的组合，完整数据见同名 JSON。双倍成本对手续费与滑点加倍后重放，成交数和数量可能不同。",
        "",
        "| 最长持有 | 模型 | 命中 / 成交 | 盈亏比 | 毛收益 | 手续费 | 点差与其他成本 | 净收益 | 双倍净收益 | 最大回撤 | 延长笔数 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    names = {"linear": "线性", "tree": "LightGBM", "meta": "LightGBM 加早期过滤"}
    for k, v in d["results"].items():
        m = v["selection"]
        if not m["trades"]:
            continue
        order, mode, _, family = k.split("-")
        label = ("市价" if order == "market" else "限价") + " " + mode[4:] + " 分钟"
        cols = [
            label,
            names[family],
            f"{m['wins']} / {m['trades']}",
            number(m["payoff"]),
            number(m["gross"]),
            number(m["fees"]),
            number(m["spread"] + m["slippage"] - m["limit_delta"]),
            number(m["net"]),
            number(m["stress_net"]),
            number(m["drawdown"], True),
            str(m["extended"]),
        ]
        lines.append("| " + " | ".join(cols) + " |")
    lines.extend(
        [
            "",
            "毛收益用每次成交时的中间价和实际模拟数量计算。其他成本含滑点、取整、分批止盈价格上限与挂单成交价差。单项显示值经四舍五入。",
            "",
            "## 训练段成本核对",
            "",
            f"{len(raw)} 组原始信号中，{sum(x['passed'] for x in raw)} 组符合毛收益筛选条件，"
            f"{sum(x['net']>0 for x in raw)} 组扣费后盈利。各组独立回放，窗口分别从 1,000 USDT 开始。",
            "",
            "| 成交方式 | 最长分钟 | 资产 | 信号 | 笔数 | 毛收益 | 总成本 | 净收益 | 通过毛收益筛选 |",
            "|---|---:|---|---|---:|---:|---:|---:|---|",
        ]
    )
    for k, v in d["groups"].items():
        order, mode = k.split("-")
        for r in v["raw"].values():
            lines.append(
                "| "
                + " | ".join(
                    [
                        "市价" if order == "market" else "限价",
                        mode[4:],
                        "币种" if r["asset"] == "coin" else "美股及 ETF",
                        STYLES[r["style"]],
                        str(r["trades"]),
                        number(r["gross"]),
                        number(r["gross"] - r["net"]),
                        number(r["net"]),
                        "是" if r["passed"] else "否",
                    ]
                )
                + " |"
            )
    lines.extend(
        [
            "",
            "## 仓位检查",
            "",
            "同一训练段全部六类市价机会逐笔检查。每次独立使用 1,000 USDT，不代表组合成交或预测命中。",
            "杠杆按实际止损距离计算，最高 10 倍。单笔计划风险上限 0.25%，趋势减弱与高摩擦会减少仓位。"
            "行情跳空可能造成额外损失。",
            "",
            "| 标的 | 候选 | 旧版可开 | 新版可开 |",
            "|---|---:|---:|---:|",
        ]
    )
    for sym, r in cap.items():
        lines.append(f"| {sym} | {r['candidates']} | {r['before']} | {r['after']} |")
    lines.extend(
        [
            "",
            f"共 {sum(r['stale'] for r in report['audit'].values())} 个标的秒报价失效，"
            f"其中 {sum(r['stale_with_trades'] for r in report['audit'].values())} 个标的秒有成交记录。缺失数据未补价。",
            "",
            "[币安公开档位](https://www.binance.com/bapi/futures/v1/friendly/future/common/brackets) · "
            "[实验方案](../btc_event_bot/OKX_V6_PLAN.md) · [逐笔明细](OKX-V6-batch.json)",
            "",
        ]
    )
    if "overall" in report:
        m = report["overall"]
        lines.extend(
            [
                "## 历史留出",
                "",
                f"共 {m['trades']} 笔，净收益 {number(m['net'])} USDT，"
                f"双倍成本 {number(m['stress_net'])} USDT。",
                "",
            ]
        )
    path.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8")
