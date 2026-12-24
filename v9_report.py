"""Publish only complete paired replays. No wallet or deployment access."""

import csv
import json
from math import isclose
from datetime import datetime, timezone
from .v9_replay import OUT, FIRST, END, CAL, DAY, gate, base, p, verify_baseline


def date(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def checked(item):
    m, ts = item["metrics"], item["records"]
    if (
        m["flags"]
        or m["stress_flags"]
        or m["triple_flags"]
        or len(ts) != m["trades"]
        or sum(t["net"] > 0 for t in ts) != m["wins"]
        or not isclose(sum(t["net"] for t in ts), m["net"], abs_tol=1e-7)
    ):
        raise ValueError("Replay totals or market integrity failed")
    return m


def publish():
    v8 = json.loads((OUT / "OKX-V8-batch.json").read_text())
    detail = [
        [
            "信号周期（分钟）",
            "持仓上限（分钟）",
            "成交方式",
            "类别",
            "方向",
            "形态",
            "成交笔数",
            "盈利笔数",
            "非重叠时段",
            "第1段净收益",
            "第2段净收益",
            "第3段净收益",
            "毛收益",
            "净收益",
            "双倍成本净收益",
            "三倍成本净收益",
            "初筛结果",
        ]
    ]
    trades = [
        [
            "信号周期（分钟）",
            "持仓上限（分钟）",
            "成交方式",
            "入场 UTC",
            "出场 UTC",
            "合约",
            "方向",
            "形态",
            "数量",
            "杠杆",
            "退出原因",
            "毛收益",
            "成交成本",
            "净收益",
        ]
    ]
    table = []
    runs = {}
    for tf, holds in p.HOLDS.items():
        r = json.loads((OUT / f"OKX-V9-{tf}m.json").read_text())
        if (
            r["plan"] != p.PLAN
            or r["first"] != FIRST
            or r["end"] != END
            or r["minutes"] != tf
            or not gate.complete(r["audit"], 42)
        ):
            raise ValueError("Coverage mismatch")
        for hold in holds:
            for ex in base.EXECUTIONS:
                item = r["runs"][f"{ex}-{hold}"]
                if item["hold"] != hold or item["execution"] != ex or len(item["raw"]) != 12:
                    raise ValueError("Unexpected group")
                if tf == 5:
                    verify_baseline(item["raw"], v8["results"][ex]["raw"])
                m = checked(item)
                runs[tf, hold, ex] = item
                name = "限价" if ex == "limit" else "市价"
                table.append(
                    f"| {tf} | {hold} | {name} | {m['scored']} | {m['trades']} | {m['win_rate']:.1%} | {m['gross']:+.2f} | {m['cost']:.2f} | {m['net']:+.2f} | {m['stress_net']:+.2f} | {m['triple_net']:+.2f} | {m['drawdown']:.3%} | {m['pf']:.2f} |"
                )
                for t in item["records"]:
                    trades.append(
                        [
                            tf,
                            hold,
                            name,
                            date(t["at"]),
                            date(t["closed"]),
                            t["symbol"],
                            "多" if t["side"] == 1 else "空",
                            base.STYLES[t["style"]],
                            t["qty"],
                            t["lev"],
                            t["reason"],
                            t["gross"],
                            t["gross"] - t["net"],
                            t["net"],
                        ]
                    )
                for tag, group in item["raw"].items():
                    asset, side, i = tag.split("-")
                    w = group["windows"]
                    if gate.raw_issues(w) != group["issues"]:
                        raise ValueError("Inconsistent admission")

                    def total(k):
                        return sum(x[k] for x in w)

                    detail.append(
                        [
                            tf,
                            hold,
                            name,
                            "主流币" if asset == "coin" else "美股",
                            "多" if side == "long" else "空",
                            base.STYLES[int(i)],
                            total("trades"),
                            total("wins"),
                            total("clusters"),
                            *[x["net"] for x in w],
                            *[total(k) for k in ("gross", "net", "stress_net", "triple_net")],
                            "、".join(group["issues"]) or "通过",
                        ]
                    )
    for key, rows in (("groups", detail), ("trades", trades)):
        with (OUT / f"OKX-V9-{key}.csv").open("w", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerows(rows)

    def paired(h):
        return {(t["at"], t["symbol"], t["side"]): t for t in runs[60, h, "limit"]["records"]}

    short, long = paired(30), paired(240)
    keys = short.keys() & long.keys()
    a, b = [sum(tr[k]["net"] for k in keys) for tr in (short, long)]
    exact = [k for k in keys if short[k]["qty"] == long[k]["qty"]]
    delta = sum(long[k]["net"] - short[k]["net"] for k in exact)
    m = runs[60, 240, "limit"]["metrics"]
    weekly = [sum(t["net"] for t in long.values() if (t["at"] - FIRST) // (7 * DAY) == i) for i in range(6)]
    n = sum(x["metrics"]["net"] > 0 for x in runs.values())
    passed = sum(x[-1] == "通过" for x in detail[1:])
    lines = [
        "# OKX 永续合约 · V9 低频回放",
        "",
        f"2026-11-05 至 12-16 UTC，22 个合约，42 天。14 个组合中 {n} 个含费盈利，前 27 天独立分组初筛通过 {passed} / 168。所有数据均已用于开发，不构成独立验证。",
        "",
        "## 组合结果",
        "",
        "每行独立从 1,000 USDT 起算，按时间连续回放，收益不可相加。信号和持仓上限以分钟计，盈亏与成本以 USDT 计。PF 为盈利总额与亏损绝对总额之比。双倍、三倍仅增加手续费和滑点，并重新撮合及计算仓位。",
        "",
        "| 信号 | 上限 | 方式 | 候选 | 成交 | 胜率 | 毛盈亏 | 成本 | 净盈亏 | 双倍净盈亏 | 三倍净盈亏 | 最大回撤 | PF |",
        "|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        *table,
        "",
        "5 分钟和 15 分钟组合触发了 8% 回撤暂停，实际成交未覆盖全部日期。5 分钟初筛的 24 组、每组三个窗口均复现 V8。分组回放各自独立，不能与连续组合直接相加。",
        "",
        "## 1 小时信号的限价对照",
        "",
        f"两种退出规则有 {len(keys)} 笔入场时间、合约、方向相同，持仓上限从 30 分钟增加至 4 小时后，这些交易的净盈亏由 {a:+.2f} 变为 {b:+.2f}。其中数量也相同的 {len(exact)} 笔合计改善 {delta:+.2f}。",
        "",
        f"延长组平均持仓 {m['minutes']:.1f} 分钟。去掉最大盈利一笔后，其余交易合计 {m['net']-max(t['net'] for t in long.values()):+.2f}。按入场日划分的六个七天区间依次为 "
        + "、".join(f"{x:+.2f}" for x in weekly)
        + "。",
        "",
        "## 事后检查 · 主流币 1 小时趋势回踩做空",
        "",
        "看到全期结果后追加，末段仍属已见数据。前段为三个独立九天窗口，后段为单独回放。样本不足，不作为选型依据。",
        "",
        "| 方式 | 上限 | 前 27 天笔数 | 前段净收益 | 前段双倍 | 后 15 天胜 / 笔 | 后段净收益 | 后段双倍 | 后段三倍 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    extra = json.loads((OUT / "OKX-V9-posthoc.json").read_text())
    if extra["start"] != CAL or extra["end"] != END or not extra["diagnostic_only"]:
        raise ValueError("Unexpected post hoc period")
    for k, item in extra["results"].items():
        ex, hold = k.split("-")
        w = runs[60, int(hold), ex]["raw"]["coin-short-1"]["windows"]
        mm = checked(item)
        lines.append(
            f"| {'市价' if ex=='market' else '限价'} | {hold} | {sum(t['trades'] for t in w)} | {sum(t['net'] for t in w):+.2f} | {sum(t['stress_net'] for t in w):+.2f} | {mm['wins']} / {mm['trades']} | {mm['net']:+.2f} | {mm['stress_net']:+.2f} | {mm['triple_net']:+.2f} |"
        )
    lines += [
        "",
        "## 验收与风控",
        "",
        "按收盘时间对齐 K 线，最大周期另用 24 天历史预热。成交使用逐秒盘口和主动量确认。保留原仓位、杠杆、止损和冷却规则，超过 30 分钟仅延长仍盈利的仓位，资金费结算前退出。每组初筛至少 60 笔、40 个非重叠时段，并检查跨段及双倍成本收益。无合格分组时不训练、不切换钱包。",
        "",
        "[168 个分组](OKX-V9-groups.csv) · [逐笔模拟成交](OKX-V9-trades.csv)",
    ]
    (OUT / "OKX-V9-report.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    publish()
