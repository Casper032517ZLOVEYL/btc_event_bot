"""Read-only verification and export of the predeclared V12 experiment."""

import csv
from datetime import datetime, timezone
import json
from math import isclose, isfinite
from statistics import mean, median

from . import v12_replay as r, v12_policy as p, v8_gate
from .v12_history import OUT, JAN, TAIL, DAY, STOP, COINS
from .v5_raw import total


def require(ok, problem):
    if not ok:
        raise ValueError(problem)


def utc(t, fmt="%Y-%m-%d %H:%M:%S"):
    return datetime.fromtimestamp(t, timezone.utc).strftime(fmt)


def name(k):
    if k == p.CONTROL:
        return "V11 小时回踩做空"
    kind, side = k.split("-")
    return p.LABELS[kind] + ("做空" if side == "short" else "做多")


def check_span(m, start, end, records):
    require((m["start"], m["end"]) == (start, end), "Incorrect time boundary")
    require(m["signals"] >= m["trades"] >= m["wins"] >= 0, "Invalid number of fills")
    require(
        all(isfinite(m[k]) for k in ("gross", "net", "stress_net", "drawdown", "stress_dd", "mark30")),
        "Invalid value",
    )
    if records is None:
        return
    require(
        len(records) == m["trades"] and sum(t["net"] > 0 for t in records) == m["wins"],
        "Fill count mismatch",
    )
    require(len({(t["symbol"], t["at"]) for t in records}) == len(records), "Duplicate entry")
    for t in records:
        require(start <= t["at"] < t["closed"] < end and t["symbol"] in COINS, "Invalid fill")
        require(t["fees"] >= 0 and t["qty"] > 0 and t["side"] in (-1, 1), "Invalid cost or size")
        require(
            isclose(
                t["gross"] - t["spread"] + t["limit_delta"] - t["slippage"] - t["fees"],
                t["net"],
                abs_tol=1e-7,
            ),
            "Cost mismatch",
        )
    for field, amount in total(records, m).items():
        if field in ("net", "gross", "spread", "fees", "limit_delta", "slippage"):
            require(isclose(m[field], amount, abs_tol=1e-7), "Ledger mismatch")


def summary(w):
    d = {
        k: sum(m[k] for m in w)
        for k in (
            "signals",
            "trades",
            "wins",
            "net",
            "gross",
            "fees",
            "stress_net",
            "stress_trades",
            "mark30",
            "clusters",
        )
    }
    d["rate"] = d["wins"] / d["trades"] if d["trades"] else None
    d["max_window_dd"] = max(m["drawdown"] for m in w)
    return d


def evidence(lock, walk, test):
    r.verify()
    key = lock["chosen"]
    src = r.digest()
    require(
        all(
            d["chosen"] == key and d["plan"] == r.PLAN and d["source"] == src for d in (lock, walk, test)
        ),
        "Freeze mismatch",
    )
    require(
        lock["audit"]["seconds"] == (TAIL - r.FIRST) * len(COINS)
        and test["audit"]["seconds"] == (STOP - TAIL) * len(COINS),
        "Incomplete coverage",
    )
    hist = {}
    for k in r.ALL:
        item = lock["results"][k]
        w = item["windows"]
        require(
            len(w) == 3 and sum(m["trades"] for m in w) == len(item["records"]), "Missing training data"
        )
        for m, (a, b) in zip(w, r.SECTIONS[:3]):
            check_span(m, a, b, [t for t in item["records"] if a <= t["at"] < b])
        require(
            r.gross_ok(w) == item["gross_pass"] and v8_gate.raw_issues(w) == item["issues"],
            "Invalid screen",
        )
        hist[k] = list(w)
    require(
        (r.choose(hist, False) or "relay-short") == key
        and lock["qualified"] == (r.gross_ok(hist[key]) and r.net_ok(hist[key])),
        "Wrong candidate",
    )
    require(len(walk["fixed"]) == len(walk["walk"]) == len(r.SECTIONS) - 3, "Missing segment")
    for row, fixed, (a, b) in zip(walk["walk"], walk["fixed"], r.SECTIONS[3:]):
        require(
            (row["start"], row["end"]) == (a, b) and row["stats"][key] == fixed["metrics"],
            "Wrong segment",
        )
        require(
            row["rolling"] == r.choose({k: w[-3:] for k, w in hist.items()}, True)
            and row["expanding"] == r.choose(hist, True),
            "Non-causal selection",
        )
        for k in r.ALL:
            m = row["stats"][k]
            check_span(m, a, b, fixed["records"] if k == key else None)
            hist[k].append(m)
    for k in (key, p.CONTROL):
        obj = test["checks"][k]
        check_span(obj["metrics"], TAIL, STOP, obj["records"])
    busy = {}
    for t in test["early"]:
        sym, at = t["symbol"], t["at"]
        require(
            sym in COINS
            and isfinite(t["bp"])
            and at % 900 == 0
            and busy.get(sym, JAN) <= at
            and at + 2100 < min(JAN + 42 * DAY, (at // 28800 + 1) * 28800),
            "Bad direction observation",
        )
        busy[sym] = at + 2100
    return hist


def performance(records):
    wins = [r["net"] for r in records if r["net"] > 0]
    losses = [-r["net"] for r in records if r["net"] < 0]
    if not records:
        return "无模拟成交"
    pf = f"{sum(wins)/sum(losses):.2f}" if losses else "—"
    ratio = f"{mean(wins)/mean(losses):.2f}" if wins and losses else "—"
    return f"平均每笔净收益 {mean(t['net'] for t in records):+.3f} USDT，盈利因子 {pf}，平均盈利与平均亏损之比 {ratio}"


def results_row(label, w):
    m = summary(w)
    rate = "—" if m["rate"] is None else f"{m['rate']:.2%}"
    return f"| {label} | {m['signals']} | {m['trades']} | {m['wins']} | {rate} | {m['gross']:+.2f} | {m['net']:+.2f} | {m['stress_net']:+.2f}（{m['stress_trades']} 笔） | {m['mark30']:+.2f} | {m['max_window_dd']:.2%} |"


def export(rows, path, columns):
    with (OUT / path).open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.DictWriter(f, columns)
        out.writeheader()
        out.writerows(rows)


def main():
    lock, walk, test = [
        json.loads((OUT / f"OKX-V12-{suffix}.json").read_text())
        for suffix in ("frozen", "walk", "independent")
    ]
    hist = evidence(lock, walk, test)
    key = lock["chosen"]
    dev = lock["results"][key]
    later = hist[key][3:]
    account = [x for seg in walk["fixed"] for x in seg["records"]]
    m = summary(later)
    recent = test["checks"][key]["metrics"]
    gate = ["开发期" + issue for issue in dev["issues"]]
    if not dev["gross_pass"]:
        gate.append("未通过毛收益初筛")
    if m["gross"] <= 0 or m["net"] <= 0 or m["stress_net"] <= 0:
        gate.append("时序复查毛收益、净收益或双倍成本收益未达标")
    if recent["trades"] < 300:
        gate.append("独立盘口检验不足 300 笔")
    if any(not v8_gate.clean(x) for x in hist[key] + [recent]):
        gate.append("行情或风控检查未通过")
    # Historical artifacts never represent post-freeze paper or blind evidence.
    gate.append("未完成冻结后 9 天前瞻和随后的 3 天盲测")
    lines = [
        "# OKX 永续合约 V12 入场信号复核",
        "",
        f"**未通过，不替换模拟策略，不重置本金。** 冻结诊断对象为{name(key)}。",
        "",
        "。".join(gate) + "。",
        "",
        "2026 年，时间均为 UTC，金额为 USDT。每个窗口独立从 1,000 开始，合计数为分段加总，回撤取最差单窗。所有成交均为公开盘口模拟。",
        "",
        "## 开发期与时序复查",
        "",
        "开发期 11 月 5 日至 12 月 1 日，共三个 9 天窗口。先要求总毛收益为正，至少两窗为正，去掉最佳窗仍为正。通过者按双倍成本净收益、正常净收益排序。V11 只作对照。",
        "",
        "| 开发候选 | 毛收益初筛 | 毛收益 | 净收益 | 双倍成本净收益 | 净额及风控初筛 |",
        "|---|---|---:|---:|---:|---|",
    ]
    for k in r.ALL:
        d = lock["results"][k]
        s = summary(d["windows"])
        lines.append(
            f"| {name(k)} | {'通过' if d['gross_pass'] else '未通过'} | {s['gross']:+.3f} | {s['net']:+.2f} | {s['stress_net']:+.2f} | {'、'.join(d['issues']) or '通过'} |"
        )
    lines += [
        "",
        f"冻结对象开发期逐日毛收益符号置换检验经六组比较校正后 p = {dev['adjusted']:.4f}。此项仅作诊断。复查期为 12 月 2 日至 20 日，旧版本曾接触该时段。以下固定规则回放不代表钱包实际开仓。",
        "",
        "| 时段或方法 | 信号 | 成交 | 盈利笔数 | 胜率 | 毛收益 | 净收益 | 双倍成本净收益 | 30 分钟毛变化 | 最大回撤 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in (key, p.CONTROL):
        lines.append(results_row(name(k) + " · 开发", hist[k][:3]))
    for w in later:
        lines.append(results_row(utc(w["start"], "%m-%d") + " 至 " + utc(w["end"] - 1, "%m-%d"), [w]))
    for k in (key, p.CONTROL):
        lines.append(results_row(name(k) + " · 复查", hist[k][3:]))
    for k in (key, p.CONTROL):
        lines.append(results_row(name(k) + " · 独立 16 小时", [test["checks"][k]["metrics"]]))
    lines += [
        "",
        f"滚动和扩展两种方法只用之前已完成的窗口选策略。四窗中分别有 {sum(x['rolling'] is None for x in walk['walk'])} 窗、{sum(x['expanding'] is None for x in walk['walk'])} 窗无合格策略。",
        "",
        f"开发期{performance(dev['records'])}。复查期{performance(account)}。",
        "",
        f"复查期间，手续费 {m['fees']:.2f}，价差、限价偏差和滑点等合计 {m['gross']-m['net']-m['fees']:.2f}。毛收益按实际模拟开平仓时点及数量以中间价核算。30 分钟毛变化假设初始仓位持有 30 分钟，仅作方向诊断。双倍成本会重新计算成交与风控，笔数可能变化。",
        "",
        "退出原因只用于事后归因，不能据此预先排除亏损仓位。限价单未成交及风控跳过均不计入胜率。保留原有持仓上限、仓位计算、日损暂停、回撤暂停及冷却规则。",
        "",
        "| 复查退出原因 | 笔数 | 毛收益 | 净收益 |",
        "|---|---:|---:|---:|",
    ]
    for reason in sorted({x["reason"] for x in account}):
        ts = [x for x in account if x["reason"] == reason]
        lines.append(
            f"| {reason} | {len(ts)} | {sum(x['gross'] for x in ts):+.2f} | {sum(x['net'] for x in ts):+.2f} |"
        )
    lines += [
        "",
        "## 独立历史检查",
        "",
        f"12 月 21 日 00:00 至 16:00 的 12 币种逐秒盘口、主动成交和标记价格按固定规则回放。原始形态 {test['audit'].get(key+'_raw',0)} 次，盘口确认后 {recent['signals']} 次，成交 {recent['trades']} 笔。仅为独立历史，不能替代冻结后的前瞻。",
        "",
    ]
    early = test["early"]
    bp = [t["bp"] for t in early]
    if bp:
        lines += [
            f"1 月 1 日至 2 月 11 日的 42 天中，共 {len(bp)} 个同币不重叠的原始形态，方向正确 {sum(x>0 for x in bp)} 个（{sum(x>0 for x in bp)/len(bp):.2%}），持平 {sum(x==0 for x in bp)} 个，顺信号均值 {mean(bp):+.2f} bp，中位数 {median(bp):+.2f} bp。",
            "",
        ]
    lines += [
        "早期检查按当前合约规格和固定 8 小时资金费边界筛选，信号后延迟 5 分钟，再观察 30 分钟。跨币种信号可能相关，未验证盘口成交，不能并入收益或钱包胜率。",
        "",
        f"计划摘要 `{lock['plan']}`",
        "",
        f"冻结代码摘要 `{lock['source']}`",
        "",
    ]
    (OUT / "OKX-V12-report.md").write_text("\n".join(lines))
    rows = []
    for k in r.ALL:
        for t in lock["results"][k]["records"]:
            rows.append(dict(stage="dev", rule=k, **t))
    for t in account:
        rows.append(dict(stage="review", rule=key, **t))
    for k, d in test["checks"].items():
        for t in d["records"]:
            rows.append(dict(stage="independent", rule=k, **t))
    for row in rows:
        row.update(entry_utc=utc(row["at"]), exit_utc=utc(row["closed"]))
    export(rows, "OKX-V12-fills.csv", list(rows[0]))
    export(
        [dict(**t, utc=utc(t["at"])) for t in early],
        "OKX-V12-direction.csv",
        ["symbol", "at", "utc", "bp"],
    )
    print("\n".join(lines))


if __name__ == "__main__":
    main()
