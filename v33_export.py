"""Rebuild the research and audit files from the frozen OKX V3.3 study."""

import csv
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from .v33_study import ENDS, LAST, DAY, ROOT, PLAN, read, recent, model_id
from .v33_policy import validated

TITLES = {
    "full": "V3.3",
    "baseline": "V3.2 同样本",
    "no_relative": "去掉相对强弱",
    "no_trend": "去掉多周期趋势",
    "no_market": "去掉市场方向",
}


def stamp(at):
    return datetime.fromtimestamp(at, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def run():
    out = Path(__file__).resolve().parents[1] / "output"
    out.mkdir(exist_ok=True)
    table = []

    def line(kind, start, end, r, note):
        table.append(
            [
                kind,
                stamp(start),
                stamp(end),
                TITLES[r["variant"]],
                r.get("train"),
                r.get("calibration"),
                r["candidates"],
                r["labels"],
                r["positive_ev"],
                r["trades"],
                r["wins"],
                round(100 * r["wins"] / r["trades"], 2) if r["trades"] else None,
                round(r["net"], 5),
                round(r["stress_net"], 5),
                round(100 * r["drawdown"], 4),
                r.get("pf"),
                r.get("mae"),
                r.get("max_score"),
                note,
            ]
        )

    batches = []
    for end in ENDS:
        folder = ROOT / f"context-{end}"
        results = read(folder, "comparison")
        r = results["full"]
        model = read(folder, "model")
        if r["plan"] != PLAN or r != read(folder, "report") or model_id(model) != r["model_id"]:
            raise ValueError("Artifact mismatch")
        batches.append(dict(end=end, comparison=results, raw_replay=read(folder, "trades")))
        for name, item in results.items():
            reason = "对照研究"
            if name == "full":
                reason = item["calibration_issue"] or (
                    "通过" if validated(item, model) else "收益验证未通过"
                )
                if end != LAST:
                    reason += "，历史复核"
            line("历史复核", end - 9 * DAY, end, item, reason)
    for key, start, end in (("additional", LAST, recent.START), ("recent", recent.START, recent.END)):
        line("追加回放", start, end, dict(r[key], variant="full"), "仅补充观察")
    expanding = read(ROOT, "context-expanding")
    for item in expanding:
        end = item["cutoff"]
        line("扩充训练集", end - 9 * DAY, end, item, "诊断用，未参与选型")
    diag = read(folder, "diagnostic")
    with (out / "OKX-V33-验证.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            "类型 开始时间(北京) 截止时间(北京) 模型 训练样本 校准样本 候选数 独立可成交数 预期净收益为正 原始回放成交 盈利笔数 胜率(%) 净收益(USDT) 双倍成本净收益(USDT) 最大回撤(%) 盈利因子 平均绝对误差(R) 最高预测(R) 说明".split()
        )
        w.writerows(table)
    with (out / "OKX-V33-逐笔诊断.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow("信号时间(北京) 合约 方向 V3.2预测(R) V3.3预测(R) 独立模拟净收益(R)".split())
        for a, b in zip(diag["baseline"]["observations"], diag["full"]["observations"], strict=True):
            if any(a[k] != b[k] for k in ("symbol", "side", "at", "realized_r")):
                raise ValueError("Mismatched labels")
            w.writerow(
                [
                    stamp(a["at"]),
                    a["symbol"],
                    "多" if a["side"] == 1 else "空",
                    a["forecast_r"],
                    b["forecast_r"],
                    a["realized_r"],
                ]
            )
    report = dict(
        plan=PLAN,
        passed=validated(r, model),
        batches=batches,
        expanded_training=expanding,
        ranking=diag,
        notes=[
            "历史批次曾用于开发。回放含手续费和滑点，缺少历史实时盘口与主动流。",
            "校准失败时仍保留原始回放，禁止切换。",
            "逐笔诊断按每个候选独立模拟，R 为单笔初始价格风险。扩充训练和排名诊断不参与切换。",
        ],
    )
    (out / "OKX-V33-验证.json").write_text(
        json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8"
    )
    print("report rows", len(table), "passed", report["passed"])


if __name__ == "__main__":
    run()
