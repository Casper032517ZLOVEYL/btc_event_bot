"""One human-readable table for each gate; no claims about unobserved P&L."""

from .v5_policy import STYLES


def publish(path, r):
    d = r["development"]
    raw = d["raw"]
    stages = {
        "rejected_in_selection": "选型未通过",
        "rejected_in_validation": "历史验证未通过",
        "needs_fresh_blind_test": "待新数据盲测",
        "paper_started": "1,000 USDT 模拟已启动",
        "rejected_in_blind_test": "盲测未通过",
    }
    ex = {"market": "市价", "limit": "限价"}
    names = {"coin": "主流币", "equity": "美股 / ETF"}
    lines = [
        f"# OKX V5 · {stages[r['stage']]}",
        "",
        "已切换新模拟钱包，原账本保留。" if r["wallet_changed"] else "原账本保留，没有重置钱包。",
        "",
        "## 毛收益筛选",
        "",
        "22 个合约。训练、校准、选型分别有 " + "、".join(f"{v:,}" for v in d["counts"]) + " 个机会。",
        f"训练期的 24 组中有 {sum(v['passed'] for v in raw.values())} 组通过，"
        f"{sum(v['net']>0 for v in raw.values())} 组扣费后盈利。每组分三个时段独立回放，跨组不合计。",
        "",
        "| 资产 | 方式 | 信号 | 成交 | 三段毛盈亏 U | 毛盈亏 U | 点差 | 挂单价差贡献 | 滑点等 | 手续费 | 净盈亏 U | 进入模型 |",
        "|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for v in raw.values():
        vals = " / ".join(f"{m['gross']:+.2f}" for m in v["windows"])
        lines.append(
            f"| {names[v['asset']]} | {ex[v['execution']]} | {STYLES[v['style']]} | {v['trades']} | {vals} | {v['gross']:+.2f} | {v['spread']:.2f} | {v['limit_delta']:+.2f} | {v['slippage']:.2f} | {v['fees']:.2f} | {v['net']:+.2f} | {'是' if v['passed'] else '否'} |"
        )
    lines += [
        "",
        "毛盈亏取相同进出场时刻和数量的买卖中间价变动。净盈亏为毛盈亏减点差，加挂单相对穿价时对手价的贡献，再减滑点、价格取整、止盈封顶差额及手续费。成交路径仍受成本和风控影响。",
        "",
        "## 三天选型段",
        "",
        "| 组合 | 状态 | 信号 | 成交 | 胜率 | 净盈亏 U | 双倍成本 U | 三倍成本 U | 最大回撤 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]

    def row(tag, status, m):
        win = "—" if not m["trades"] else f"{m['win_rate']:.2%}"
        lines.append(
            f"| {tag} | {status} | {m['scored']} | {m['trades']} | {win} | {m['net']:+.2f} | {m['stress_net']:+.2f} | {m['triple_net']:+.2f} | {m['drawdown']:.2%} |"
        )

    for k, m in d["controls"].items():
        row(ex[k], "仅毛收益筛选", m)
    for k, v in d["results"].items():
        row(k, v["status"], v["selection"])
    if "overall" in r:
        row(d["choice"], "九天留出", r["overall"])
        for i, w in enumerate(r["windows"], 1):
            for k in ("fixed", "expanding"):
                row(f"窗口 {i}", k, w[k])
    else:
        lines += ["", "未选出符合要求的组合，未进行最后 9 天收益验证和新数据盲测。"]
    if "blind_metrics" in r:
        m = r["blind_metrics"]
        lines += [
            "",
            f"三天新数据盲测成交 {m['trades']} 笔，净盈亏 {m['net']:+.2f} U，双倍成本 {m['stress_net']:+.2f} U。",
        ]
    lines += [
        "",
        "压力测试提高费率和滑点并重新执行，成交和仓位可能变化。没有成交的零盈亏不能证明策略有效。选型数据与旧实验重合。",
    ]
    path.with_suffix(".md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def explain(path, result):
    rows = [
        "# V5 选型失败复核",
        "",
        "只使用开发段。以下对照不参与选型，不写入模拟钱包。各行独立回放，不能相加。",
        "",
        "## 只去掉收益校准",
        "",
        "保留原概率校准和原有风控。LightGBM 和带早期止损筛选的版本共用同一个收益预测头，表中仅统计一次。",
        "",
        "| 成交 | 模型 | 候选 | 未满足成交条件 | 仓位或风险限制 | 成交数 | 盈利数 | 净收益 U |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for k, tag in (("market", "市价"), ("limit", "限价")):
        for method, record in result[k]["before_return_calibration"].items():
            m = record["metrics"]
            skips = m["skips"]
            rows.append(
                f"| {tag} | {method} | {m['scored']} | {skips.get('unfilled',0)} | {skips.get('risk',0)+skips.get('size',0)} | {m['trades']} | {m['wins']} | {m['net']:+.2f} |"
            )
    rows += [
        "",
        "## 通过毛收益条件的各组在三天选型期的独立表现",
        "",
        "| 执行 | 资产 | 信号 | 成交 | 毛盈亏 U | 净盈亏 U |",
        "|---|---|---|---:|---:|---:|",
    ]
    for k, tag in (("market", "市价"), ("limit", "限价")):
        for code, m in result[k]["by_style"].items():
            asset, style = code.split("-")
            rows.append(
                f"| {tag} | {'主流币' if asset=='coin' else '美股 / ETF'} | {STYLES[int(style)]} | {m['trades']} | {m['gross']:+.2f} | {m['net']:+.2f} |"
            )
    rows += [
        "",
        "## 训练期逐标的可交易性",
        "",
        "单笔按 1,000 USDT 独立检查，不含并发和冷却。以市价路径为例，限价明细见同名 JSON。",
        "风险下限采用最小 ATR 比例 0.12%、止损距离 1.4 ATR、最多偏离四分之一止损距离的入场价，以及双边手续费和退出滑点。忽略正的最小价格步长，得到最宽松下限。原模拟强平余量按预设最大杠杆倒数减维持保证金率计算。这些为项目模拟参数。",
        "",
        "| 合约 | 候选 | 未成交 | 距离拦截 | 深度或最小数量 | 可开仓 | 风险下限 bp | 强平余量 bp |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for sym, s in result["market"]["capacity"].items():
        rows.append(
            f"| {sym} | {s['candidates']} | {s['unfilled']} | {s['distance_reject']} | {s['depth_or_lot']} | {s['feasible']} | {s['min_risk_bps']:.2f} | {s['headroom_bps']:.2f} |"
        )
    path.with_suffix(".md").write_text("\n".join(rows) + "\n", encoding="utf-8")
