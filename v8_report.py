"""Local, reproducible paper screen reports."""

from datetime import datetime, timezone
from .v8_policy import STYLES
from .v34_data import DAY


def date(t):
    return datetime.fromtimestamp(t, timezone.utc).date().isoformat()


def publish(path, report):
    stage = dict(
        preview="流程自检",
        rejected_in_selection="未通过选型",
        invalid_data="行情校验失败",
        selected="等待九天独立验证",
        rejected_in_validation="未通过九天验证",
        needs_blind="等待三天盲测",
        rejected_in_blind="未通过盲测",
        approved="验收通过，待核对模拟钱包",
        paper_started="模拟钱包已启动",
    )
    first, end = report["first"], report["end"]
    tr, ca, sel = report["counts"]
    summary = []
    passed = profit = 0
    for execution, item in report["results"].items():
        for key, group in item["raw"].items():
            asset, d, i = key.split("-")
            words = [
                "市价" if execution == "market" else "限价",
                "主流币" if asset == "coin" else "美股",
                "多" if d == "long" else "空",
                STYLES[int(i)],
            ]
            windows = group["windows"]

            def total(field):
                return sum(w[field] for w in windows)

            n = total("trades")
            profit += total("net") > 0
            passed += not group["issues"]
            values = [str(n), f"{total('wins')/n:.1%}" if n else "—"]
            values += [f"{total(k):+.3f}" for k in ("gross", "net", "stress_net", "triple_net")]
            summary.append(
                "| " + " | ".join(words + values + ["、".join(group["issues"]) or "通过"]) + " |"
            )
    lines = [
        f"# OKX V8 · {stage[report['stage']]}",
        "",
        f"{date(first)} 至 {date(end-DAY)} UTC，共 {(end-first)//DAY} 天，覆盖 {len(report['audit'])} 个合约。",
        f"按时间切分后，训练段有 {tr} 个候选，校准段 {ca} 个，选型段 {sel} 个。",
        f"训练段含费净盈利 {profit} 组，满足原始信号门槛 {passed} / {len(summary)} 组。",
        "已见历史仅用于开发。各组从独立的 1,000 USDT 模拟本金开始，交易可能重叠，盈亏不可相加。",
        "双倍、三倍回放同时提高手续费和滑点，并重新模拟成交与仓位。所有盈亏单位为 USDT。",
        "",
        "| 成交 | 市场 | 方向 | 信号 | 笔数 | 胜率 | 毛盈亏 | 净盈亏 | 双倍净盈亏 | 三倍净盈亏 | 初筛结果 |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---|",
        *summary,
        "",
        "## 模型与验收",
        "",
    ]
    if not passed:
        lines.append("未进入机器学习，尚无样本外胜率。")
    for execution, item in report["results"].items():
        for k, d in item["diagnostics"].items():
            lines.append(
                f"- {execution} · {k} · 训练 {d['train']} 笔，校准 {d['calibration']} 笔。{d.get('issue','校准通过')}"
            )
        if item["metrics"]:
            m = item["metrics"]
            lines.append(
                f"- {execution} 选型段共 {m['trades']} 笔，净收益 {m['net']:+.3f}，双倍成本 {m['stress_net']:+.3f}。"
            )
    for field, label in (("overall", "九天独立验证"), ("blind_metrics", "三天盲测")):
        if field in report:
            m = report[field]
            lines.append(
                f"- {label}共 {m['trades']} 笔，盈利 {m['wins']} 笔，净收益 {m['net']:+.3f}，双倍成本 {m['stress_net']:+.3f}，最大回撤 {m['drawdown']:.2%}。"
            )
    lines.append("仅限模拟。自检结果不授权切换钱包。")
    path.with_suffix(".md").write_text("\n".join(lines) + "\n")
