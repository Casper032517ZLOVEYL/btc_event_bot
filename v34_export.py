"""Export aggregate results and the unfiltered diagnostic fills separately from the active trial."""

import csv, json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from .v34_data import START, END, DIR, DAY, UNIVERSE
from .v32_data import read
from .v34_policy import validated


def stamp(t):
    return datetime.fromtimestamp(t, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def run():
    out = Path(__file__).resolve().parents[1] / "output"
    out.mkdir(exist_ok=True)
    r = read(DIR, "report")
    m = read(DIR, "model")
    ablation = read(DIR, "ablation")
    records = read(DIR, "diagnostic_trades")
    assert len(records) == ablation["both"]["trades"]
    assert abs(sum(t["net"] for t in records) - ablation["both"]["net"]) < 1e-8
    assert validated(r, m) == r["passed"]
    data = dict(
        validation=r,
        ablation=ablation,
        universe=UNIVERSE,
        begin=stamp(START),
        end_exclusive=stamp(END),
        timezone="UTC+8",
        notes=[
            "诊断组跳过收益模型，保留交易风控，各行独立回放。",
            "盘口按秒采样。历史未复原实时标记价、预估资金费或真实网络延时。",
            "本段 K 线已用于开发，不能作为全新盲测。",
        ],
    )
    (out / "OKX-V34-验证.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
    )
    names = dict(breakout="持续突破", pullback="趋势回踩", reclaim="区间反转")
    filters = dict(basic="基础条件", book="增加五档盘口确认", flow="增加主动成交确认", both="两项均增加")
    with (out / "OKX-V34-验证.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            "类别 开始(北京) 截止(北京) 条件 候选 成交 盈利笔数 胜率% 净收益USDT 每笔净收益USDT 手续费USDT 最大回撤% 盈利因子 双倍成本成交 双倍成本净收益USDT".split()
        )

        def write(kind, label, d, a=END - 9 * DAY, b=END):
            n = d["trades"]
            w.writerow(
                [
                    kind,
                    stamp(a),
                    stamp(b),
                    label,
                    d["candidates"],
                    n,
                    d["wins"],
                    round(d["wins"] * 100 / n, 2) if n else None,
                    round(d["net"], 6),
                    round(d["net"] / n, 6) if n else None,
                    round(d["fees"], 6),
                    round(d["drawdown"] * 100, 4),
                    d["pf"],
                    d["stress_trades"],
                    round(d["stress_net"], 6),
                ]
            )

        write("正式验证", "V3.4 全部规则", r)
        for d in r["windows"]:
            write("独立窗口", "V3.4 全部规则", d, d["start"], d["end"])
        for k, name in filters.items():
            write("跳过收益筛选的诊断", name, ablation[k])
        for k, name in names.items():
            write("跳过收益筛选的单策略诊断", name, r["diagnostic"][k])
    with (out / "OKX-V34-逐笔对照.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            "类别 开仓(北京) 平仓(北京) 合约 方向 策略 入场价 末次退出价 原因 手续费USDT 净收益USDT".split()
        )
        for t in records:
            w.writerow(
                [
                    "双确认诊断，跳过收益筛选",
                    stamp(t["at"]),
                    stamp(t["closed"]),
                    t["symbol"],
                    "多" if t["side"] == 1 else "空",
                    names[t["style"]],
                    t["entry"],
                    t["exit"],
                    t["reason"],
                    round(t["fees"], 8),
                    round(t["net"], 8),
                ]
            )


if __name__ == "__main__":
    run()
