"""Publish a human-readable copy of the decision, independent of dashboard availability."""

from datetime import datetime, timezone


def number(x, pct=False):
    if x is None:
        return "—"
    return f"{x:.2%}" if pct else f"{x:.2f}"


def row(tag, m):
    values = [
        tag,
        m["trades"],
        number(m["net"]),
        number(m["stress_net"]),
        number(m["fees"]),
        number(m["win_rate"], True),
        number(m["payoff"]),
        number(m["pf"]),
        number(m["drawdown"], True),
        m["clusters"],
        "/".join(map(str, m["early_stops"])),
    ]
    return "| " + " | ".join(map(str, values)) + " |"


def publish(path, r):
    d = r["development"]
    stages = dict(
        preview="小范围流程测试",
        rejected_in_selection="选型未通过",
        rejected_in_validation="历史验证未通过",
        needs_fresh_blind_test="已冻结，等待新数据盲测",
        rejected_in_blind_test="盲测未通过",
        paper_started="已启动新模拟钱包",
    )
    lines = [
        f"# OKX V4 · {stages[r['stage']]}",
        "",
        (
            "新模拟账本已启用，初始本金 1,000 USDT。"
            if r["wallet_changed"]
            else "模拟钱包未切换，原账本保留。"
        ),
        "",
        "合约范围为 " + "、".join(r["universe"]) + "。",
        "",
        "训练、校准和选型的候选信号数依次为 "
        + " / ".join(map(str, d["counts"]))
        + "。仅统计完成入场确认的机会，成交还需通过仓位和风险检查。",
        "",
        "，".join(f"{k} {v} 组" for k, v in d["selection_counts"].items()) + "。",
    ]
    if d.get("data_review_required") or r.get("data_review_required"):
        lines += ["", "发现成交与过期盘口重叠，数据核查未通过，禁止切换。"]
    if r.get("model_id"):
        lines += ["", f"冻结组合为 `{d['choice']}`，模型标识为 `{r['model_id']}`。"]
    header = [
        "",
        "| 组合或时段 | 成交 | 净盈亏 U | 双倍成本净盈亏 U | 手续费 U | 胜率 | 盈亏比 | PF | 最大回撤 | 非重叠持仓组 | 5/10/15 分钟内止损 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    if "overall" in r:
        lines += ["", "## 样本外验证"] + header + [row("九天合计", r["overall"])]
        for w in r["windows"]:
            t = datetime.fromtimestamp(w["start"], timezone.utc).date().isoformat()
            lines.extend([row(t + " 固定", w["fixed"]), row(t + " 走步", w["expanding"])])
        if r.get("blind_metrics"):
            lines.append(row("新数据盲测", r["blind_metrics"]))
        lines += ["", "各窗口分别从 1,000 USDT 开始，九天合计按连续持仓回放。"]
    else:
        lines += ["", "未启用样本外验证，以下选型数据不能用于估计未来收益。"]
    lines += ["", "## 三天选型"] + header
    for k, v in sorted(d["results"].items(), key=lambda pair: -pair[1]["selection"]["stress_net"]):
        lines.append(row(k + " · " + v["status"], v["selection"]))
    lines += [
        "",
        "## 单组特征对照",
        "",
        "固定市价、移动保护、规则状态和二次筛选，依次移除模型输入。原有入场条件保持不变。",
    ] + header
    for k, tag in dict(
        full="全部", btc="去除 BTC", peers="去除同类强弱", flow="去除盘口和成交", minute="去除一分钟变化"
    ).items():
        lines.append(row(tag, d["ablation"][k]))
    lines += [
        "",
        "费用已计入净盈亏。限价订单只在穿价后模拟成交，不能验证实际排队位置。持仓组按重叠时间合并，不保证统计独立。",
    ]
    target = path.with_suffix(".md")
    temp = target.with_suffix(".md.tmp")
    temp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temp.replace(target)
