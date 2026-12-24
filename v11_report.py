"""Format only validated archive results and independently timestamped event checks."""

import json
from datetime import datetime, timezone
from .v11_data import PLAN, OUT


def read(name):
    return json.loads((OUT / name).read_text())


def dt(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def write():
    r = read("OKX-V11-replay.json")
    if r["plan"] != PLAN:
        raise ValueError("Unexpected plan")
    g = read("Gate-twap-check.json")
    b = read("Binance-index-check.json")
    a = r["audit"]
    short = r["short"]["metrics"]
    early = [t["net"] for t in r["short"]["records"] if t["reason"] == "延长前净收益不足"]
    lines = [
        "# 1 小时趋势回踩与事件合约复核",
        "",
        f"OKX 永续 · {dt(r['start'])} 至 {dt(r['end']-1)} UTC · 12 个币种 · 每个方向独立使用 1,000 USDT 模拟本金。",
        "",
        f"初筛结果为{'、'.join(r['short']['issues']) or '初筛通过，仍需正式验收'}。未启用新钱包。"
        "正式验收仍需 300 笔样本外成交、成本压力测试与冻结后前瞻和盲测。",
        "",
        "## 做空损益来源",
        "",
        f"做空共 {short['signals']} 次信号，{short['trades']} 笔成交。按实际模拟进出时点的盘口中间价计算，毛收益 {short['gross']:+.3f} USDT。"
        f"手续费 {short['fees']:.3f} USDT，点差 {short['spread']:.3f} USDT，限价成交相对触价差额 {short['limit_delta']:+.3f} USDT，"
        f"滑点等剩余成本 {short['slippage']:.3f} USDT。净额 {short['net']:+.3f} USDT。",
        "",
        f"其中 {len(early)} 笔在信号发出约 30 分钟后因预计净收益不足退出，合计 {sum(early):+.3f} USDT。"
        "退出原因只描述当时状态，不能据此判断取消退出规则后的盈亏。",
        "",
        "## 数据与执行",
        "",
        f"按整点扫描 {a['hours']:,} 个币种时点。回踩形态满足 {a['setups']} 次，主动成交方向和强度满足 {a['pressure']} 次。"
        f"核对 {a['trade_days']} 个合约日的相关成交窗口和 {a['book_days']} 个合约日的真实 L2 盘口。"
        "盘口按候选时点下载，不能据此推算全市场任意时点的成交。"
        "本轮使用了旧项目见过的五分钟线，盘口是新增历史数据，不能视作冻结后前瞻。",
        "",
        f"旧区间 {r['reference']['trades']} 笔做空记录与指标逐笔复现，未计入本轮。"
        f"另核对 12 月 20 日最后 8 小时的 {r['tail']['matched_bars']} 个五分钟成交量，未触发回踩信号。",
        "",
        "采用盘口穿价限价模拟，保留原仓位和止损限制。正常、双倍和三倍费率与滑点均重新撮合，成交笔数可以不同。资金费结算前至少 60 秒退出。净额单位为 USDT。",
        "",
        "## 完整区间与分段表现",
        "",
        "| 方向与期间 | 信号 | 盈利 / 成交 | 独立时段 | 胜率 | 净额 | 每笔净额 | PF | 最大回撤 | 双倍净额 | 三倍净额 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]

    def num(v):
        return "—" if v is None else f"{v:.3f}"

    for side, key in (("做空候选", "short"), ("做多对照", "long")):
        x = r[key]
        for m in [x["metrics"], *x["windows"]]:
            label = dt(m["start"]) + " 起14天" if "start" in m else "42 天"
            wr = f'{m["win_rate"]:.2%}' if m["trades"] else "—"
            lines.append(
                f"|{side} · {label}|{m['signals']}|{m['wins']}/{m['trades']}|{m['clusters']}|{wr}|{num(m['net'])}|{num(m['avg_net'])}|{num(m['pf'])}|{m['drawdown']:.2%}|{num(m['stress_net'])}|{num(m['triple_net'])}|"
            )
    lines += [
        "",
        "每个 14 天窗口重新初始化，完整区间连续运行。各窗口的净额之和可能与完整区间不同。",
        "",
        "## 事件合约方向复核",
        "",
    ]
    prev, now = g["matched_baseline"], g["agreement"]
    lines += [
        f"Gate BTC 5 分钟 TWAP · {dt(now['start'])} 至 {dt(now['end'])} UTC。"
        f"以同轮已核验官方结果对照，同一批 {now['n']} 轮中原走势规则命中 {prev['hits']} 次（{prev['hits']/prev['n']:.2%}），"
        f"加上概率确认后命中 {now['hits']} 次（{now['hits']/now['n']:.2%}）。"
        f"新规则另跳过 {g['skipped_baseline']['n']} 轮。历史采用秒级归档的每轮首次匹配，实时报价到达时刻可能不同。",
        "",
        f"币安 BTCUSDT 10 分钟指数 · {dt(b['end']-8*86400)} 至 {dt(b['end']-1)} UTC。"
        f"最强 15% 候选去重后命中 {sum(m['hits'] for m in b['top'].values())}/{b['recent']['n']}，"
        f"按方向校准前后 Brier 分数为 {b['recent']['raw']:.6f} 和 {b['recent']['shrunk']:.6f}，越低越好。"
        "方向和候选排序未改，校准只调整概率估计。方向命中按下一分钟开盘指数与十分钟后指数计算，平价记错。",
        "",
        "两组事件结果均为历史复核，未使用真实账户成交或含费兑付，不能推断事件合约收益。",
    ]
    (OUT / "OKX-V11-report.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    write()
