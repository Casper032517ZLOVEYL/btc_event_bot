"""Publish reconciled records separately for each prespecified period."""

from datetime import datetime, timezone
import csv
from math import isclose
from .v10_replay import MAIN, SECTIONS, OUT, p, complete, verify, json, v8_gate

SECTIONS_CN = {
    "dev": "42 天开发回放",
    "bridge": "3 天衔接检查（含已见行情）",
    "check": "留出的 16 小时历史行情",
}
NAMES = {
    "v9": "V9 全形态 · 4 小时",
    "pull": "原整点回踩 · 4 小时",
    "short": "原主流币整点回踩空 · 4 小时",
    "sym": "5 分钟回踩确认 · 对称 4 小时",
    "asym": "非对称 4 小时",
    "asym-30": "非对称 30 分钟",
    MAIN: "主方案 · 非对称动态延长",
}


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def value(v, fmt):
    return format(v, fmt) if v is not None else "—"


def check(tag, r):
    start, end = SECTIONS[tag]
    if (
        r["section"] != tag
        or (r["start"], r["end"]) != (start, end)
        or r["plan"] != p.PLAN
        or not complete(r["audit"], start, end)
        or set(r["runs"]) != set(NAMES)
        or r["wallet_changed"]
    ):
        raise ValueError("Section mismatch")
    for v in r["runs"].values():
        m, ts = v["metrics"], v["records"]
        if (
            len(ts) != m["trades"]
            or sum(t["net"] > 0 for t in ts) != m["wins"]
            or any(m[k] for k in ("flags", "stress_flags", "triple_flags"))
            or not isclose(sum(t["net"] for t in ts), m["net"], abs_tol=1e-8)
            or any(
                not start <= t["at"] < t["closed"] < end
                or not isclose(
                    t["gross"] - t["spread"] + t["limit_delta"] - t["slippage"] - t["fees"],
                    t["net"],
                    abs_tol=1e-7,
                )
                for t in ts
            )
        ):
            raise ValueError("Inconsistent trade history")


def publish():
    verify()
    data = {tag: json.loads((OUT / f"OKX-V10-{tag}.json").read_text()) for tag in SECTIONS}
    for tag, r in data.items():
        check(tag, r)
    dev = data["dev"]
    if (
        dev["passed_groups"]
        or set(dev["raw"]) != set(p.base.GROUPS)
        or any(
            not v8_gate.raw_issues(g["windows"]) or g["issues"] != v8_gate.raw_issues(g["windows"])
            for g in dev["raw"].values()
        )
    ):
        raise ValueError("Expected a verified rejection")
    trades = [
        [
            "区间",
            "方案",
            "合约",
            "方向",
            "入场 UTC",
            "退出 UTC",
            "数量",
            "杠杆",
            "毛盈亏",
            "手续费",
            "点差成本",
            "限价差额",
            "滑点成本",
            "净盈亏",
            "原因",
        ]
    ]
    lines = [
        "# OKX V10 · 小时趋势回踩未通过收益初筛",
        "",
        "主方案四个分组均未通过。未启动机器学习训练，未替换模拟策略，未进入冻结后 9 天前瞻和 3 天盲测。原模拟账本保留。",
        "",
        "22 个永续合约，各区间与方案均独立从 1,000 USDT 模拟。金额单位为 USDT，各行可能包含相同交易，不可相加。双倍及三倍测试增加手续费和滑点后重新撮合，数量和成交结果可变化。所有时间为 UTC。",
        "",
        "新增 3 天 16 小时逐秒回放。成交文件按 UTC+8 分日，12 月 21 日文件下载时返回 404，截到 12 月 20 日 16:00 UTC。逐秒成交量已逐根核对五分钟线。衔接段使用了旧项目接触过的行情，另留最后 16 小时检查冻结规则，均不能代替前瞻验收。",
        "",
    ]
    for tag, r in data.items():
        rows = r["audit"].values()
        lines.extend(
            [
                "## " + SECTIONS_CN[tag],
                "",
                f"{stamp(r['start'])} 至 {stamp(r['end'])}（不含）。共 {sum(x['matched_bars'] for x in rows):,} 根五分钟线，{sum(x['stale'] for x in rows):,} 个合约秒盘口无效且无成交，跳空超过 5% 共 {sum(x['price_breaks'] for x in rows)} 处。使用原行情过滤和断连保护。",
                "",
                "| 方案 | 信号 | 盈利笔数 / 成交 | 独立时段 | 胜率 | 毛盈亏 | 成本 | 净盈亏 | 双倍 | 三倍 | PF | 最大回撤 |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for name, label in NAMES.items():
            item = r["runs"][name]
            m = item["metrics"]
            lines.append(
                f"| {label} | {m['signals']} | {m['wins']} / {m['trades']} | {m['clusters']} | {value(m['win_rate'],'.1%')} | {m['gross']:+.2f} | {m['gross']-m['net']:.2f} | {m['net']:+.2f} | {m['stress_net']:+.2f} | {m['triple_net']:+.2f} | {value(m['pf'],'.2f')} | {m['drawdown']:.2%} |"
            )
            for t in item["records"]:
                trades.append(
                    [
                        tag,
                        label,
                        t["symbol"],
                        "多" if t["side"] > 0 else "空",
                        stamp(t["at"]),
                        stamp(t["closed"]),
                        *[
                            t[k]
                            for k in (
                                "qty",
                                "lev",
                                "gross",
                                "fees",
                                "spread",
                                "limit_delta",
                                "slippage",
                                "net",
                                "reason",
                            )
                        ],
                    ]
                )
        lines.append("")
    lines.extend(
        [
            "## 开发期前 27 天初筛",
            "",
            "按资产与方向分别回放，每段 9 天。各组要求合计至少 60 笔、40 个非重叠时段，至少两段盈利，双倍成本盈利且去掉最佳段仍盈利。",
            "",
            "| 方向 | 成交 | 时段 | 第一段 | 第二段 | 第三段 | 双倍合计 | 未通过项 |",
            "|---|---:|---:|---:|---:|---:|---:|---|",
        ]
    )
    for name, g in dev["raw"].items():
        w = g["windows"]
        lines.append(
            f"| {name} | {sum(x['trades'] for x in w)} | {sum(x['clusters'] for x in w)} | "
            + " | ".join(f"{x['net']:+.2f}" for x in w)
            + f" | {sum(x['stress_net'] for x in w):+.2f} | {'、'.join(g['issues'])} |"
        )
    lines.extend(
        [
            "",
            "## 逐笔对照",
            "",
            "按合约、方向、入场秒配对。仓位受各自账户净值与风控影响。dev 为开发期，bridge 为衔接期，check 为留出的 16 小时。",
            "",
            "| 区间 | 对照 | 同入场笔数 | 前者同入场净收益 | 后者同入场净收益 | 仅前者笔数及净收益 | 仅后者笔数及净收益 |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
    )
    for tag, r in data.items():
        for a, b in (("sym", "asym"), ("asym-30", "asym"), ("asym", MAIN)):
            x, y = [
                {(t["symbol"], t["side"], t["at"]): t["net"] for t in r["runs"][k]["records"]}
                for k in (a, b)
            ]
            common = x.keys() & y.keys()
            lines.append(
                f"| {tag} | {NAMES[a]} → {NAMES[b]} | {len(common)} | {sum(x[k] for k in common):+.2f} | {sum(y[k] for k in common):+.2f} | {len(x)-len(common)} 笔 / {sum(x[k] for k in x.keys()-common):+.2f} | {len(y)-len(common)} 笔 / {sum(y[k] for k in y.keys()-common):+.2f} |"
            )
    lines.extend(
        [
            "",
            "## 留出段的主方案成交",
            "",
            "| 合约 | 方向 | 入场 UTC | 出场 UTC | 同入场 30 分钟对照 | 主方案净收益 | 出场原因 |",
            "|---|---|---|---|---:|---:|---|",
        ]
    )
    chk = data["check"]["runs"]
    ref = {(t["symbol"], t["at"], t["side"]): t["net"] for t in chk["asym-30"]["records"]}
    for t in sorted(chk[MAIN]["records"], key=lambda t: t["at"]):
        net = ref.get((t["symbol"], t["at"], t["side"]))
        lines.append(
            f"| {t['symbol']} | {'多' if t['side']==1 else '空'} | {stamp(t['at'])} | {stamp(t['closed'])} | {value(net,'+.2f')} | {t['net']:+.2f} | {t['reason']} |"
        )
    lines.extend(
        [
            "",
            "## 更早的方向检查",
            "",
            "12 个主流币从 2026-02-14 到 06-19 共 36,288 根新小时线。预热 6 天，余下每 40 天分段。仅按小时收盘回踩，延后一小时观察随后四小时价格。沿用项目的合约精度快照，未复原历史规格变化。没有逐秒撮合、仓位管理和扣费。不同币种可能同向重叠，命中率不能视作交易胜率。",
            "",
            "| 方向 | 命中 / 样本 | 命中率 | 分段平均方向收益（基点） |",
            "|---|---:|---:|---|",
        ]
    )
    for d, windows in dev["direction"].items():
        n = sum(x["n"] for x in windows)
        wins = sum(x["wins"] for x in windows)
        lines.append(
            f"| {'空' if d=='-1' else '多'} | {wins} / {n} | {wins/n:.2%} | "
            + "、".join(value(w["mean_bp"], "+.2f") for w in windows)
            + " |"
        )
    lines.extend(
        ["", "[固定研究方案](../btc_event_bot/OKX_V10_PLAN.md) · [逐笔模拟成交](OKX-V10-trades.csv)", ""]
    )
    with (OUT / "OKX-V10-trades.csv").open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(trades)
    (OUT / "OKX-V10-report.md").write_text("\n".join(lines))


if __name__ == "__main__":
    publish()
