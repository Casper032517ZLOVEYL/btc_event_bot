"""Render the fixed comparison. No access to raw market data or account credentials."""

import json
import csv
from math import isclose
from . import v19_replay as sim
from .v16_report import reconcile
from .v14_report import number

REPORT = sim.OUT / "OKX-V19-report.md"
CHECKPOINTS = sim.OUT / "OKX-V19-checkpoints.csv"


REASONS = {
    "Larger drawdown": "最差分段回撤高于 V11",
    "No verified improvement in gross per unit cost": "每单位成本的毛收益未超过 V11",
    "Checkpoint loss per entry": "30 分钟退出损失摊至每笔入场后高于 V16",
    "Nonpositive without best day": "剔除最佳入场日后未盈利",
    "Fewer than two profitable subperiods": "盈利分段少于两个",
    "Under 300 out-of-sample fills": "样本外成交不足 300 笔",
    "Win rate under 50% or unavailable": "胜率未达到 50%",
    "PF at most 1.3 or unavailable": "盈利因子未超过 1.3",
    "Payoff below 1.5 or unavailable": "盈亏比未达到 1.5",
    "Nonpositive net": "基础成本下未盈利",
    "Nonpositive stress_net": "双倍成本下未盈利",
    "Did not beat V11": "净收益未超过 V11",
    "Under 40 signal batches": "不同入场信号时点不足 40 个",
    "Concentrated in best symbol": "剔除最佳品种后未盈利",
    "Symbol concentration": "总收益非正或最佳品种贡献超过 40%",
    "Nonpositive daily bootstrap lower bound": "日收益重采样下界未超过零",
}


def panel(result, pair):
    sim.verify(result, pair)
    rows = result["results"]
    lines = [
        "|策略|信号|盈利笔数 / 成交|胜率|毛收益|总成本|净收益|双倍成本净收益|三倍成本净收益|最大回撤|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for key, row in rows.items():
        reconcile(row, key)
        m = row["full"]["metrics"]
        lines.append(
            f"|{key.upper()}|{m['signals']}|{m['wins']} / {m['trades']}|{number(m['win_rate'],'.1%')}|"
            f"{m['gross']:+.3f}|{m['gross']-m['net']:.3f}|{m['net']:+.3f}|{m['stress_net']:+.3f}|"
            f"{m['triple_net']:+.3f}|{m['drawdown']:.2%}|"
        )
    lines += [
        "",
        "|策略|第一段|第二段|第三段|最差分段回撤|毛收益 / 成本|PF|盈亏比|去最佳入场日|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for key, row in rows.items():
        m = row["full"]["metrics"]
        blocks = [x["metrics"] for x in row["blocks"]]
        nets = "|".join(f"{b['net']:+.3f}" for b in blocks)
        summary = sim.v.r.summarize(row["full"]["records"])
        lines.append(
            f"|{key.upper()}|{nets}|{max(b['drawdown'] for b in blocks):.2%}|"
            f"{number(sim.v.efficiency(m))}|{number(m['pf'])}|{number(m['payoff'])}|"
            f"{summary['without_best_day']:+.3f}|"
        )
    lines += [
        "",
        "|策略|30 分钟退出|该组毛收益|该组净收益|该组净收益 / 全部入场数|其他退出净收益|",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for key, row in rows.items():
        ts = row["full"]["records"]
        ck = sim.checkpoint(ts)
        gross = sum(t["gross"] for t in ts if t["reason"] == sim.CHECKEXIT)
        lines.append(
            f"|{key.upper()}|{ck['count']}|{gross:+.3f}|{ck['net']:+.3f}|"
            f"{number(ck['per_entry'],'+.3f')}|{row['full']['metrics']['net']-ck['net']:+.3f}|"
        )
    if pair == sim.TEST:
        audit = result["audit"]
        stats = sim.robustness(rows["v19"]["full"]["records"], pair)
        lines += [
            "",
            f"共扫描 12 个币种，核对 {audit['volume_bins']:,} 个五分钟成交量区间，"
            f"使用 {audit['flows']} 个标的日的逐笔成交、{audit['books']} 个标的日的 L2 深度。"
            f"V19 有 {stats['batches']} 个不同的入场信号时点。去最佳标的后为 "
            f"{stats['without_best_symbol']:+.3f} USDT。按样本起点切分 24 小时，"
            f"5,000 次有放回重采样的总净收益 5% 分位为 {stats['lower']:+.3f} USDT。"
            "只有四个日块，分位数只作风险提示。",
        ]
    return lines + ["", "以下条件未通过验收。", "", *["- " + REASONS.get(msg, msg) for msg in result["issues"]], ""]


def diagnostics(dev):
    with CHECKPOINTS.open(newline="") as f:
        rows = list(csv.DictReader(f))
    lines = [
        "## 30 分钟退出诊断（仅开发期）",
        "",
        "逐笔固定原入场、仓位，单独跳过时间检查。保留止损、移动保护、资金费前退出与四小时上限。"
        "未重新分配仓位，不能把差额直接计入组合收益。详见[逐笔对照](OKX-V19-checkpoints.csv)。",
        "",
        "|策略|检查退出|继续后转盈|亏损扩大|原净收益|继续后净收益|最差单笔变化|",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for key in ("v16", "v19"):
        ts = [r for r in rows if r["rule"] == key]
        ck = sim.checkpoint(dev["results"][key]["full"]["records"])
        if len(ts) != ck["count"] or not isclose(
            sum(float(t["net"]) for t in ts), ck["net"], abs_tol=1e-7
        ):
            raise ValueError("Checkpoint rows diverged")
        later = [float(t["continued"]) for t in ts]
        diff = [float(t["delta"]) for t in ts]
        lines.append(
            f"|{key.upper()}|{len(ts)}|{sum(x>0 for x in later)}|{sum(x<0 for x in diff)}|"
            f"{ck['net']:+.3f}|{sum(later):+.3f}|{number(min(diff,default=None),'+.3f')}|"
        )
    return lines


def main():
    dev = json.loads(sim.DEVELOPMENT.read_text())
    test = json.loads(sim.HOLDOUT.read_text())
    status = "历史验收未通过" if dev["issues"] or test["issues"] else "历史通过，前瞻验证待完成"
    lines = [
        "# V19 · V16 反弹做空入场复核",
        "",
        f"**{status}，保留模拟钱包原账本。** 各组从独立的 1,000 USDT 开始，金额均为模拟 USDT。"
        "另需九天前瞻与随后三天盲测。",
        "",
        "以 [GitHub 基线](https://github.com/Casper032517ZLOVEYL/btc_event_bot/commit/e9086a7b84c222c02e1b9efffe25d2d7f98a6801) "
        "为准。按[冻结方案](../OKX_V19_PLAN.md)将距前低筛选替换为 12 小时方向、标的及 BTC 一小时方向和两次成本检查。"
        "保留原 30 分钟退出与仓位限制。旧版回放精确复现，再按现有保证金要求复算，开发期 V16 有一笔 LTC 从 10 倍降至 9 倍，净收益不变。",
        "",
        "## 样本外历史 | 2026-12-21 08:00 至 12-25 08:00 UTC，三段各 32 小时",
        "",
        "与 V18 历史截止相隔八小时。规则在采集前于本地冻结。同期行情可能已被旧模拟器观察，"
        "本研究没有使用其交易结果。该段不能计作冻结后的实时盲测。",
        "",
        *panel(test, sim.TEST),
        "### 成交与成本",
        "",
        "按 V15 的逐笔成交分类重查 V19 的 28 个信号。30 秒挂单期内，12 次未触价，9 次触价但未达到穿价条件，"
        "另有 1 次被组合风控拦截。6 笔成交只产生 0.354 USDT 毛收益，手续费 0.603、价差 0.067、"
        "滑点与取整 0.086、限价执行损失 0.172 USDT。手续费一项已超过毛收益。",
        "",
        "双倍成本下成交 5 笔，三倍成本下成交 3 笔。亏损缩小伴随成交集合变化。V11 在两组压力下均未成交。",
        "",
        "## 开发期 | 2026-11-05 至 12-16 UTC，三段各 14 天",
        "",
        "本段用于形成候选。V16 原有未过滤回放中，通过距前低筛选的 100 笔合计亏损 11.04 USDT，"
        "其余 70 笔合计盈利 13.61 USDT。重新匹配组合会改变成交集合。",
        "",
        *panel(dev, sim.DEV),
        *diagnostics(dev),
        "",
        "V16 的 79 笔检查退出中，37 笔继续持有会扩大亏损。跳过检查虽减少了该组的总亏损，"
        "但未消除入场后的逆向波动。V19 在开发期的改善主要来自其他退出，"
        "其净收益由 +20.631 增至 +48.239 USDT。样本外同类交易仅两笔，合计 +0.616 USDT。",
        "",
        "## 口径与复核",
        "",
        "数据取自 [OKX 历史数据](https://www.okx.com/historical-data)及公开行情接口。"
        "盘口按秒重建，限价单必须穿价，队列位置未知。使用固定合约规格及保证金快照，"
        "每边手续费 5 bp，逆向滑点 1 bp 后按最小价位取整。总成本包括价差和限价成交偏差。"
        "压力测试加倍或三倍手续费及滑点并重新匹配，不直接倍乘已发生的总成本。分段独立重开，未重复计数。"
        "所有交易都在下一次资金费前退出。",
        "",
        "从项目父目录运行 `python3 -B -m btc_event_bot.v19_report` 复核已归档结果。"
        "项目父目录的 `output/` 需含 V13 至 V19 原始报告。"
        "全量重放另需本地 V16 市场缓存和 V19 数据，已归档的冻结结果禁止覆盖。",
        "",
    ]
    REPORT.write_text("\n".join(lines))


if __name__ == "__main__":
    main()
