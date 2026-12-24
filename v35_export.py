"""Reproducible matched exits and portfolio-level metrics, kept separate from the running ledger."""

from pathlib import Path
import csv, json
from .v34_export import stamp
from .v34_data import END, DAY, ROOT
from .v32_data import read
from .v35_policy import validated

DIR = ROOT / "v35"


def run():
    out = Path(__file__).resolve().parents[1] / "output"
    out.mkdir(exist_ok=True)
    report = read(DIR, "report")
    paired = read(DIR, "paired")
    ablation = read(DIR, "attribution")
    if validated(report, read(DIR, "model")) != report["passed"]:
        raise ValueError("Approval mismatch")
    data = dict(
        validation=report,
        attribution=ablation,
        timezone="UTC+8",
        notes=[
            "正式验证保留校准和正收益筛选，对照跳过收益筛选，单独执行风险控制。",
            "逐笔按相同入场价格和数量配对，不叠加跨交易的持仓限制和连亏冷却。",
            "原测试期已用于开发，追加一天未参与训练。历史缺少秒内路径、标记价强平及当时预估资金费。",
        ],
    )
    (out / "OKX-V35-验证.json").write_text(
        json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8"
    )
    with (out / "OKX-V35-验证.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            "用途 开始(北京) 截止(北京) 版本 候选 成交 盈利笔数 胜率% 净收益USDT 每笔净收益USDT 平均盈利USDT 平均亏损绝对值USDT 盈亏比 盈利因子 手续费USDT 最大回撤% 双倍成本成交 双倍成本净收益USDT".split()
        )

        def add(kind, label, r, a=END - 9 * DAY, b=END):
            n = r["trades"]
            w.writerow(
                [
                    kind,
                    stamp(a),
                    stamp(b),
                    label,
                    r["candidates"],
                    n,
                    r["wins"],
                    round(r["wins"] * 100 / n, 2) if n else None,
                    round(r["net"], 6),
                    round(r["net"] / n, 6) if n else None,
                    r.get("avg_win"),
                    r.get("avg_loss"),
                    r.get("payoff_ratio"),
                    r["pf"],
                    round(r["fees"], 6),
                    round(r["drawdown"] * 100, 4),
                    r["stress_trades"],
                    round(r["stress_net"], 6),
                ]
            )

        add("正式验证", "V3.5", report)
        for r in report["windows"]:
            add("独立窗口", "V3.5", r, r["start"], r["end"])
        add("追加验证", "V3.5", report["additional"]["validation"], END, END + DAY)
        for name, label in (("before", "V3.4"), ("after", "V3.5")):
            add("跳过收益筛选", label, report["diagnostic"][name])
            add("追加对照，跳过收益筛选", label, report["additional"]["diagnostic"][name], END, END + DAY)
        for key, label in (
            ("fixed_target", "固定 2R 目标"),
            ("original_stop", "保留原初始止损"),
            ("original_trail", "保留原移动止损"),
        ):
            add("单项还原，跳过收益筛选", label, ablation[key])
    with (out / "OKX-V35-配对.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            "样本 开仓(北京) 合约 方向 策略 成交价 数量 旧平仓(北京) 新平仓(北京) 旧原因 新原因 旧净收益USDT 新净收益USDT 改善USDT 旧净收益R 新净收益R 触发新增保护 新止损穿价".split()
        )
        for segment, label in (("test", "九天测试"), ("additional", "追加一天")):
            for t in paired[segment]:
                x, y = t["before"], t["after"]
                w.writerow(
                    [
                        label,
                        stamp(t["at"]),
                        t["symbol"],
                        "多" if t["side"] == 1 else "空",
                        {"breakout": "持续突破", "pullback": "趋势回踩", "reclaim": "区间反转"}[t["style"]],
                        t["price"],
                        t["qty"],
                        stamp(x["closed"]),
                        stamp(y["closed"]),
                        x["reason"],
                        y["reason"],
                        round(x["net"], 8),
                        round(y["net"], 8),
                        round(t["delta"], 8),
                        x["r"],
                        y["r"],
                        "是" if y["protected"] else "否",
                        "是" if y["gap_through_stop"] else "否",
                    ]
                )


if __name__ == "__main__":
    run()
