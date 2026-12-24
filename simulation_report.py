"""Read-only audit report for the finished 72-hour OKX paper ledger.
Opens SQLite with ``mode=ro`` + ``PRAGMA query_only``; no network, no
credentials, no ledger writes. Reusable on an archived round:
``python3 -m btc_event_bot.simulation_report [--db PATH] [--json] [--output PATH]``.
Conventions: closed = numeric ``closed``; only closed rows with finite ``net``
enter performance stats. Win/loss/flat = net >0 / <0 / =0; win rate = wins /
priced closed (flats in denominator). Gross P&L, PF, avg win/loss and payoff
use fee-inclusive ``net``; ``net_before_fees = net + fees``. No ``end`` column:
end = start + 72h; status = ended (flat, max(heartbeat, last curve t) >= end) /
paused (halted=1) / running. Days use Beijing close date. ``trial.gaps`` counts
step intervals >15s; it is NOT the sparse curve interval count, and the DB
keeps no per-gap start/end log.
"""
from __future__ import annotations
import argparse, hashlib, json, math, sqlite3, statistics, sys
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from .storage import DEFAULT_INDEX_DB, LOCAL
HORIZON, GAP_SECONDS, CLOSE_TOL = 72 * 3600, 15, 1.5  # curve t is int(now); closed is float
BJ, UTC = timezone(timedelta(hours=8)), timezone.utc
TABLES = ("trial", "trades", "curve", "skips")
LIVE_NAME, LEGACY_SPEC = "btc-index.okx72.sqlite3", "legacy-2026-12"
class ReportError(RuntimeError):
    """Friendly error: CLI prints it and exits 2 without a traceback."""
def _num(v):
    if v is None or isinstance(v, bool): return None
    try: x = float(v)
    except (TypeError, ValueError): return None
    return x if math.isfinite(x) else None
def _epoch(v):
    x = _num(v); return int(x) if x is not None and x.is_integer() else x
def _iso(ts, tz):
    if ts is None: return None
    s = datetime.fromtimestamp(ts, tz).isoformat(timespec="seconds")
    return s[:-6] + "Z" if tz is UTC and s.endswith("+00:00") else s
def _utc(ts): return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M:%S")
def _bj(ts, short=False):
    return "—" if ts is None else datetime.fromtimestamp(ts, BJ).strftime("%m-%d %H:%M:%S" if short else "%Y-%m-%d %H:%M:%S")
def _n(v, digits=2, sign=False):
    if v is None: return "—"
    r = round(float(v), digits); s = f"{0.0 if abs(r) < 0.5 * 10 ** -digits else r:,.{digits}f}"
    return f"+{s}" if sign and r > 0 else s
def _p(v, digits=2, sign=False): return "—" if v is None else _n(v, digits, sign) + "%"
def _table(headers, aligns, rows):
    head = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---:" if a == "r" else "---" for a in aligns) + " |"]
    return head + ["| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in row) + " |" for row in rows]
def default_db_path():
    derived = Path(DEFAULT_INDEX_DB).with_suffix(".okx72.sqlite3"); live = Path(LOCAL) / LIVE_NAME
    return derived if derived.is_file() else live if live.is_file() else derived
def open_readonly(path):
    path = Path(path).expanduser()
    if not path.is_file(): raise ReportError(f"账本文件不存在：{path}")
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        con.row_factory = sqlite3.Row; con.execute("PRAGMA query_only = ON")
    except sqlite3.Error as exc: raise ReportError(f"无法只读打开账本：{path}（{exc}）") from exc
    return con
def _sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""): h.update(chunk)
    return h.hexdigest()
def load_ledger(path):
    path = Path(path).expanduser()
    if not path.is_file(): raise ReportError(f"账本文件不存在：{path}")
    try:
        stat, digest, con = path.stat(), _sha256(path), open_readonly(path)
        with closing(con):
            names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
            missing = [t for t in TABLES if t not in names]
            if missing: raise ReportError("账本缺少数据表：" + "、".join(missing) + "；无法生成报告")
            trial = [dict(r) for r in con.execute("SELECT * FROM trial ORDER BY id")]
            if not trial: raise ReportError("账本为空：trial 表没有轮次记录，无法生成报告")
            if len(trial) != 1: raise ReportError(f"trial 表应只有 1 行，实际 {len(trial)} 行")
            trades = [dict(r) for r in con.execute("SELECT * FROM trades ORDER BY id")]
            curve = [dict(r) for r in con.execute("SELECT t, equity FROM curve ORDER BY t")]
            skips = [dict(r) for r in con.execute("SELECT * FROM skips ORDER BY period")]
    except (sqlite3.Error, OSError) as exc: raise ReportError(f"读取账本失败：{path}（{exc}）") from exc
    return {"path": str(path.resolve()), "bytes": stat.st_size, "mtime": stat.st_mtime, "sha256": digest,
            "trial": trial[0], "trades": trades, "curve": curve, "skips": skips}
def _stats(rows):
    nets = [r["net"] for r in rows]; win = [v for v in nets if v > 0]; loss = [v for v in nets if v < 0]
    n, w, l, gp, gl = len(nets), len(win), len(loss), float(sum(win)), float(sum(loss))
    aw, al = (gp / w if w else None), (gl / l if l else None)
    return {"count": n, "wins": w, "losses": l, "flats": n - w - l, "win_rate": w / n if n else None,
            "win_rate_pct": w / n * 100 if n else None, "gross_profit": gp, "gross_loss": gl,
            "profit_factor": gp / abs(gl) if gl else None, "avg_win": aw, "avg_loss": al,
            "payoff_ratio": aw / abs(al) if aw is not None and al else None, "net": float(sum(nets)),
            "avg_net": sum(nets) / n if n else None, "fees": float(sum(r["fees"] for r in rows)),
            "funding": float(sum(r["funding"] for r in rows))}
def _trade(row, i):
    closed, opened, side = _num(row.get("closed")), _num(row.get("opened")), _num(row.get("side")); reason, symbol = row.get("reason"), row.get("symbol")
    return {"id": row.get("id", i + 1), "symbol": str(symbol) if symbol not in (None, "") else "未注明",
            "side": int(side) if side is not None else None, "opened": opened, "closed": closed, "net": _num(row.get("net")),
            "fees": _num(row.get("fees")) or 0.0, "funding": _num(row.get("funding")) or 0.0,
            "funding_at": _num(row.get("funding_at")), "margin": _num(row.get("margin")) or 0.0,
            "reason": reason.strip() if isinstance(reason, str) and reason.strip() else "未注明"}
def _side(side): return {1: "做多", -1: "做空"}.get(side, "方向未注明")
def _gap(curve, index, trades):
    start, end = curve[index][0], curve[index + 1][0]
    held = sorted((t for t in trades if t["opened"] is not None and t["opened"] <= end
                   and (t["closed"] is None or t["closed"] >= end)), key=lambda t: (t["opened"], t["id"]))
    at_end = [t for t in held if t["closed"] is not None and abs(t["closed"] - end) <= CLOSE_TOL]
    items = [{"id": t["id"], "symbol": t["symbol"], "side": t["side"], "net": t["net"], "reason": t["reason"],
              "opened_bjt": _bj(t["opened"]), "closed_bjt": _bj(t["closed"]),
              "held_seconds": (t["closed"] - t["opened"]) if t["closed"] is not None else None,
              "opened_before_gap": t["opened"] <= start, "closed_at_gap_end": t in at_end} for t in held]
    return {"from": start, "to": end, "seconds": end - start, "hours": (end - start) / 3600,
            "from_bjt": _iso(start, BJ), "to_bjt": _iso(end, BJ), "trades": items,
            "net": float(sum(t["net"] for t in held if t["net"] is not None)),
            "strict_ids": [t["id"] for t in held if t["opened"] <= start],
            "liquidations": [t["id"] for t in at_end if t["reason"] == "模拟强平"],
            "liquidations_net": float(sum(t["net"] for t in at_end if t["reason"] == "模拟强平"))}
def _flat_stats(trades, curve, start, end):
    events = []
    for t in trades:
        if t["opened"] is not None:
            a, b = max(t["opened"], start), min(t["closed"] if t["closed"] is not None else end, end)
            if b > a: events += [(a, 1), (b, -1)]
    events.sort(key=lambda e: (e[0], e[1])); cur = peak = 0; flat, floor = [], start
    for ts, change in events:
        if change == 1:
            if cur == 0 and ts > floor: flat.append((floor, ts))
            cur += 1; peak = max(peak, cur)
        else:
            cur -= 1
            if cur == 0: floor = ts
    if cur == 0 and end > floor: flat.append((floor, end))
    longest = max(flat, key=lambda z: (z[1] - z[0], -z[0])) if flat else None
    out = {"max_concurrent": peak, "longest_flat": None}
    if longest:
        a, b = longest; inside = [p for p in curve if a - CLOSE_TOL <= p[0] <= b + CLOSE_TOL]
        gaps = [inside[i + 1][0] - inside[i][0] for i in range(len(inside) - 1)]
        out["longest_flat"] = {"from": a, "to": b, "hours": (b - a) / 3600, "curve_points": len(inside),
            "median_interval_seconds": float(statistics.median(gaps)) if gaps else None,
            "opened_inside": sum(1 for t in trades if t["opened"] is not None and a < t["opened"] < b),
            "closed_inside": sum(1 for t in trades if t["closed"] is not None and a < t["closed"] < b)}
    return out
def _breakdowns(trades):
    dirs = []
    for side, label in ((1, "做多"), (-1, "做空")):
        group = [t for t in trades if t["side"] == side]
        if group: dirs.append({"side": side, "label": label, **_stats(group)})
    others = [t for t in trades if t["side"] not in (1, -1)]
    if others: dirs.append({"side": None, "label": "方向未注明", **_stats(others)})
    sym, day, reason = defaultdict(list), defaultdict(list), defaultdict(list)
    for t in trades:
        sym[t["symbol"]].append(t); day[datetime.fromtimestamp(t["closed"], BJ).strftime("%Y-%m-%d")].append(t); reason[t["reason"]].append(t)
    symbols = sorted(({"symbol": k, **_stats(v)} for k, v in sym.items()), key=lambda x: (x["net"], x["symbol"]))
    days = [{"date": k, "longs": sum(t["side"] == 1 for t in v), "shorts": sum(t["side"] == -1 for t in v), **_stats(v)} for k, v in sorted(day.items())]
    reasons = sorted(({"reason": k, **_stats(v)} for k, v in reason.items()), key=lambda x: (-x["count"], x["net"], x["reason"]))
    return dirs, symbols, days, reasons
def _sensitivity(trades, principal, days, symbols):
    base = sum(t["net"] for t in trades); pct = lambda v: v / principal * 100 if principal else None
    rows = [{"key": "all", "label": "基准（全部有效已平仓）", "net": base, "return_pct": pct(base)}]
    losers = sorted((s for s in symbols if s["net"] < 0), key=lambda s: (s["net"], s["symbol"]))[:3]
    if losers:
        net = base - sum(s["net"] for s in losers)
        rows.append({"key": "exclude_top3_losing_symbols", "label": "剔除净亏损最多 " + str(len(losers)) + " 个标的（" + "、".join(s["symbol"] for s in losers) + "）", "net": net, "return_pct": pct(net)})
    liqs = [t for t in trades if t["reason"] == "模拟强平"]
    if liqs:
        net = base - sum(t["net"] for t in liqs)
        rows.append({"key": "exclude_liquidations", "label": f"剔除 {len(liqs)} 笔模拟强平", "net": net, "return_pct": pct(net)})
    if days:
        best = max(days, key=lambda d: (d["net"], d["date"]))
        rows.append({"key": "best_day", "label": f"最佳自然日（{best['date']}，{best['count']} 笔）", "net": best["net"], "return_pct": pct(best["net"])})
    return rows
def build_report(db_path=None, generated_at=None):
    """Read a ledger and return the complete report as a JSON-safe dict."""
    path = Path(db_path).expanduser() if db_path is not None else Path(default_db_path())
    ledger = load_ledger(path)
    trial, warnings = ledger["trial"], []
    start = _epoch(trial.get("start"))
    if start is None:
        raise ReportError("trial.start 缺失或无效，无法确定轮次起点")
    end = start + HORIZON
    curve = sorted((ts, eq) for ts, eq in ((_epoch(r.get("t")), _num(r.get("equity"))) for r in ledger["curve"])
                   if ts is not None and eq is not None)
    if not curve:
        raise ReportError("账本没有有效的 curve 数据，无法确定 principal")
    if len(curve) != len(ledger["curve"]):
        warnings.append(f"curve 有 {len(ledger['curve']) - len(curve)} 行无效，已忽略。")
    start_eq = next((eq for ts, eq in curve if ts == start), None)
    principal = start_eq if start_eq is not None else curve[0][1]
    if start_eq is None:
        warnings.append("curve 缺少起点记录，principal 回退到首条 curve。")
    items = [_trade(row, i) for i, row in enumerate(ledger["trades"])]
    closed = [t for t in items if t["closed"] is not None]
    open_rows = [t for t in items if t["closed"] is None]
    valid = [t for t in closed if t["net"] is not None]
    missing = [t for t in closed if t["net"] is None]
    stat = _stats(valid)
    holds = [t["closed"] - t["opened"] for t in valid if t["opened"] is not None]
    balance = principal + stat["net"]
    last_t, last_eq = curve[-1]
    equity = balance if not open_rows else last_eq
    equity_source = "balance（无未平仓）" if not open_rows else "curve[-1]（含未平仓浮动）"
    unverified = [t for t in closed if "费用待核" in t["reason"]]
    unverified_net = float(sum(t["net"] for t in valid if "费用待核" in t["reason"]))
    liqs = [t for t in valid if t["reason"] == "模拟强平"]
    crossed = [t for t in valid if t["funding_at"] is not None and t["closed"] >= t["funding_at"]]
    peak_eq, curve_dd = curve[0][1], 0.0
    for ts, eq in curve:
        peak_eq = max(peak_eq, eq)
        curve_dd = max(curve_dd, 1 - eq / peak_eq if peak_eq else 0)
    trial_peak, trial_dd = _num(trial.get("peak")), _num(trial.get("max_dd"))
    peak = trial_peak if trial_peak is not None else peak_eq
    max_dd = trial_dd if trial_dd is not None else curve_dd
    heartbeat, gaps_n = _num(trial.get("heartbeat")), max(0, int(_num(trial.get("gaps")) or 0))
    halted = bool(_num(trial.get("halted")) or 0)
    last_seen = max((v for v in (heartbeat, last_t) if v is not None), default=None)
    ended = not open_rows and last_seen is not None and last_seen >= end
    status = "ended" if ended else "paused" if halted else "running"
    status_label = {"ended": "已结束", "paused": "已暂停", "running": "运行中"}[status]
    lag = heartbeat - end if heartbeat is not None else None
    last_closed = max((t["closed"] for t in closed), default=None)
    spec = trial.get("spec")
    spec = spec.strip() if isinstance(spec, str) and spec.strip() else None
    ints = [curve[i + 1][0] - curve[i][0] for i in range(len(curve) - 1)]
    order = sorted(range(len(ints)), key=lambda i: (-ints[i], -curve[i][0]))
    longest = _gap(curve, order[0], items) if order else None
    large = [_gap(curve, i, items) for i in order if ints[i] > 3600]
    liq_gap = sorted({tid for gap in large for tid in gap["liquidations"]})
    gaps = {"heartbeat_gap_count": gaps_n, "threshold_seconds": GAP_SECONDS, "curve_points": len(curve),
            "median_interval_seconds": float(statistics.median(ints)) if ints else None,
            "intervals_over_60s": sum(v > 60 for v in ints), "intervals_over_600s": sum(v > 600 for v in ints),
            "seconds_over_600s": float(sum(v for v in ints if v > 600)),
            "intervals_over_3600s": sum(v > 3600 for v in ints),
            "seconds_over_3600s": float(sum(v for v in ints if v > 3600)),
            "longest": longest, "large_gaps": large, "liquidations_at_large_gap_end": liq_gap}
    activity = _flat_stats(items, curve, start, end)
    directions, symbols, days, reasons = _breakdowns(valid)
    sensitivity = _sensitivity(valid, principal, days, symbols)
    if not items:
        warnings.append("账本尚无交易记录（空轮次/刚启动）；胜率、盈亏比等指标不适用。")
    if missing:
        warnings.append(f"{len(missing)} 笔已平仓交易缺少有效 net（id: " + "、".join(str(t["id"]) for t in missing) + "）；已从盈亏统计剔除。")
    if open_rows:
        warnings.append(f"期末仍有 {len(open_rows)} 笔未平仓；balance/net/return 仅已实现，equity 取最新 curve 点（可能滞后）。")
    if unverified:
        warnings.append(f"{len(unverified)} 笔“跨资金费时点 · 费用待核”（{', '.join(sorted({t['symbol'] for t in unverified}))}），"
                        f"合计净 {unverified_net:+.2f}；funding 合计 {stat['funding']:.2f}，资金费未完整计提，模拟结果存在不确定性。")
    if gaps_n:
        warnings.append(f"trial.gaps={gaps_n} 是相邻 step 心跳间隔 >{GAP_SECONDS}s 的计数；账本无逐次中断明细，不能用 curve 稀疏点差还原它。")
    if lag is not None and lag > 0:
        warnings.append(f"末次 heartbeat 比名义 end 晚 {lag:.1f} 秒（{lag / 60:.1f} 分钟）。")
    if last_seen is not None and last_seen < end:
        warnings.append("最新观测早于名义 end：该轮可能仍在运行、暂停，或已停止但未完成到期收尾；状态仅按账本推断。")
    if not open_rows and abs(last_eq - balance) > 0.01:
        warnings.append(f"期末无未平仓，但最后 curve 权益 {last_eq:.2f} 与 balance {balance:.2f} 不一致。")
    longest_txt = f"{longest['seconds']:,}s（{longest['hours']:.2f}h）" if longest else "—"
    limitations = [
        f"单轮 72h、后验、非前瞻：本轮只有 1 个 72 小时窗口、{len(valid)} 笔有效已平仓、{len(symbols)} 个标的，且持仓重叠、标的相关；"
        "没有对照组或样本外验证。它既不能证明策略长期有效，也不能证明策略无效；不能用一轮结果直接证明策略有效或无效，不能据此调参。",
        f"心跳与断档：trial.gaps={gaps_n} 是相邻 step 心跳间隔 >{GAP_SECONDS}s 的计数，账本无逐次中断日志；curve 的稀疏点差"
        f"（中位 {_n(gaps['median_interval_seconds'], 0)}s、最大 {longest_txt}）是采样间隔，不能当成心跳次数。中断期间没有报价，"
        f"止损/止盈/强平/资金费只能按恢复后的下一报价处理；{len(liq_gap)} 笔模拟强平发生在 >1h 采样断档结束后的恢复报价，"
        "无法还原中断期间真实价格路径，相关仓位的成交价和盈亏具有不确定性。",
        "成本与成交近似：模拟按固定 5bp/边手续费、1bp 滑点、tick 取整，并使用 Binance USDT-M tier-1 的合成保证金/杠杆参数"
        "（并非 OKX 可执行杠杆）；未模拟盘口深度冲击、部分成交、延迟、真实交易所费率与强平引擎；强平损失按“保证金 + 入场手续费”近似。"
        "结果不是实盘可复现收益。",
        f"资金费：trades.funding 合计 {stat['funding']:.2f}（非零 {sum(t['funding'] != 0 for t in valid)} 笔）；"
        f"{len(unverified)} 笔标记“跨资金费时点 · 费用待核”（合计净 {unverified_net:+.2f}）仍按 0 计提。资金费未完整计提，模拟结果存在不确定性。",
        "事后敏感性：剔除前三大亏损标的、剔除强平、最佳自然日等均为同一轮样本内的事后探索，存在选择偏差；只能用于风险披露，"
        "不能作为下一轮参数、标的黑名单或方向选择的依据，更不能据此加杠杆。",
    ]
    return {
        "generated_at": generated_at if generated_at is not None else datetime.now(BJ).isoformat(timespec="seconds"),
        "ledger": {"path": ledger["path"], "bytes": ledger["bytes"], "mtime": ledger["mtime"],
                   "sha256": ledger["sha256"], "readonly": True},
        "trial": {"start": start, "end": end, "start_utc": _iso(start, UTC), "start_bjt": _iso(start, BJ),
                  "end_utc": _iso(end, UTC), "end_bjt": _iso(end, BJ), "status": status, "status_label": status_label,
                  "ended": ended, "halted": halted, "heartbeat": heartbeat, "heartbeat_lag_seconds": lag,
                  "gaps": gaps_n, "spec": spec or LEGACY_SPEC, "version": _epoch(trial.get("version")),
                  "curve_points": len(curve), "last_trade_closed": last_closed, "last_seen": last_seen,
                  "peak": peak, "max_dd": trial_dd},
        "metrics": {
            "principal": principal, "balance": balance, "equity": equity, "equity_source": equity_source,
            "net": stat["net"], "net_before_fees": float(sum(t["net"] + t["fees"] for t in valid)),
            "return_pct": stat["net"] / principal * 100 if principal else None,
            "fees": stat["fees"], "funding": stat["funding"],
            "funding_nonzero_count": sum(t["funding"] != 0 for t in valid), "crossed_funding_count": len(crossed),
            "unverified_count": len(unverified), "unverified_net": unverified_net,
            "unverified_symbols": sorted({t["symbol"] for t in unverified}), "trades": len(items), "closed": len(closed),
            "priced": len(valid), "missing_net": len(missing), "missing_net_ids": [t["id"] for t in missing],
            "open": len(open_rows), "max_concurrent": activity["max_concurrent"], "peak": peak, "max_drawdown": max_dd,
            "max_drawdown_pct": max_dd * 100 if max_dd is not None else None, "curve_max_drawdown_pct": curve_dd * 100,
            "median_hold_seconds": float(statistics.median(holds)) if holds else None,
            "max_hold_seconds": max(holds) if holds else None,
            **{k: stat[k] for k in ("wins", "losses", "flats", "win_rate", "win_rate_pct", "gross_profit", "gross_loss",
                                    "profit_factor", "avg_win", "avg_loss", "payoff_ratio")}},
        "reasons": reasons, "directions": directions, "symbols": symbols, "days": days, "gaps": gaps,
        "activity": activity, "skips": {"total": len(ledger["skips"])}, "sensitivity": sensitivity,
        "warnings": warnings, "limitations": limitations,
    }
def render_markdown(r):
    """Render build_report() as concise, data-driven Chinese Markdown."""
    t, m, g, a = r["trial"], r["metrics"], r["gaps"], r["activity"]
    flat = a["longest_flat"]
    out = [f"# OKX 72h 模拟账本审计报告（{_bj(t['start'])[:10]} → {_bj(t['end'])[:10]}，UTC+8）", "",
           "> **只读、离线、纯模拟。** 本报告只审计账本记录的这一轮；不联网、不读取 API 密钥、不修改账本，不构成实盘或加杠杆建议。", "",
           f"**结论：** 账本状态 **{t['status_label']}**（`{t['status']}`）。"
           + ("该轮已结束，不是当前进行中的轮次；本报告不包含之后归档/重启的新轮。" if t["status"] == "ended"
              else "该轮被风控暂停（`halted=1`）；这是暂停时快照。" if t["status"] == "paused" else "该轮仍在运行；这是进行中快照。")
           + f" 已记录 **{m['trades']}** 笔交易（有效已平仓 **{m['priced']}** 笔），净盈亏 **{_n(m['net'], sign=True)} USDT"
             f"（{_p(m['return_pct'], sign=True)}）**，手续费 **{_n(m['fees'])}**，最大回撤 **{_n(m['max_drawdown_pct'])}%**。", "",
           "## 1. 轮次与账本状态", ""]
    hb = ("—（尚无心跳）" if t["heartbeat"] is None else _bj(t["heartbeat"]) + "（UTC+8）"
          + (f"，比名义 end 晚 {t['heartbeat_lag_seconds']:.1f} 秒（{t['heartbeat_lag_seconds'] / 60:.1f} 分钟）"
             if t["heartbeat_lag_seconds"] is not None and t["heartbeat_lag_seconds"] > 0 else "")
          + f"；gaps = **{g['heartbeat_gap_count']}**（相邻 step 心跳间隔 >{g['threshold_seconds']}s 的计数，不是 curve 点数）")
    out += _table(["项目", "值"], ["l", "l"], [
        ("状态", f"{t['status_label']}（`{t['status']}`）· halted={'1' if t['halted'] else '0'} · 未平仓 {m['open']} · "
                 f"最后平仓 {_bj(t['last_trade_closed']) if t['last_trade_closed'] else '—'}（UTC+8）"),
        ("轮次起止（UTC / 北京时间）", f"{_utc(t['start'])} → {_utc(t['end'])} UTC / {_bj(t['start'])} → {_bj(t['end'])} UTC+8"),
        ("名义时长 / 规则", f"72 小时；end = start + 72h；规则 `{t['spec']}`"
                           + (f"（version {t['version']}）" if t["version"] is not None else "（旧 schema 无 version）")),
        ("末次 heartbeat / 心跳中断", hb),
        ("数据规模", f"trades {m['trades']:,} 条（已平仓 {m['closed']:,}、有效 {m['priced']:,}、缺失净值 {m['missing_net']:,}、"
                     f"未平仓 {m['open']:,}）· curve {t['curve_points']:,} 点 · skips {r['skips']['total']:,} 条"),
        ("账本 / 生成", f"`{r['ledger']['path']}` · {r['ledger']['bytes']:,} 字节 · 只读 `mode=ro` + `query_only` · 生成于 {r['generated_at']}"),
    ])
    worst = min(r["reasons"], key=lambda x: (x["net"], x["reason"]), default=None)
    tp = next((x for x in r["reasons"] if x["reason"] == "止盈"), None)
    liq = next((x for x in r["reasons"] if x["reason"] == "模拟强平"), None)
    out += ["", "## 2. 核心绩效（已平仓、`net` 已扣手续费口径）", "",
            f"基于 **{m['priced']}** 笔有效已平仓交易（缺失净值 {m['missing_net']}、未平仓 {m['open']}）。胜/负/平按 `net` 的 >0 / <0 / =0 划分；"
            "win rate 分母含平局；gross profit/loss、profit factor、avg win/loss、payoff ratio 均为**已扣手续费**的 `net` 口径。", ""]
    out += _table(["指标", "数值"], ["l", "r"], [
        ("已平仓 / 胜 / 负 / 平", f"{m['priced']:,} / {m['wins']:,} / {m['losses']:,} / {m['flats']:,}"),
        ("胜率", f"{_p(m['win_rate_pct'])}（{m['wins']}/{m['priced']}）"),
        ("盈利合计 Gross profit", _n(m["gross_profit"], sign=True)),
        ("亏损合计 Gross loss", _n(m["gross_loss"], sign=True)),
        ("Profit factor", _n(m["profit_factor"]) + ("（无亏损交易，不适用）" if m["profit_factor"] is None and m["gross_profit"] > 0 else "")),
        ("平均盈利 / 平均亏损", f"{_n(m['avg_win'], sign=True)} / {_n(m['avg_loss'], sign=True)}"),
        ("Payoff ratio（avg win / |avg loss|）", _n(m["payoff_ratio"])),
        ("净盈亏 Net", f"**{_n(m['net'], sign=True)} USDT**"),
        ("收益率（net / principal）", f"**{_p(m['return_pct'], sign=True)}**"),
        ("本金 / 期末 Balance / Equity", f"{_n(m['principal'])} / {_n(m['balance'])} / {_n(m['equity'])} USDT；权益口径 {m['equity_source']}"),
        ("最大回撤", f"**{_p(m['max_drawdown_pct'])}**（{'trial.max_dd' if t['max_dd'] is not None else 'curve 采样复算'}；"
                     f"峰值 {_n(m['peak'])}；curve 采样复算 {_p(m['curve_max_drawdown_pct'])}）"),
        ("手续费 / 未扣费前净额", f"{_n(m['fees'])} USDT（占本金 {_p(m['fees'] / m['principal'] * 100 if m['principal'] else None)}；已含在 net）"
                                  f" / {_n(m['net_before_fees'], sign=True)} USDT（net + fees）"),
        ("资金费 / 费用待核", f"funding {_n(m['funding'])}（非零 {m['funding_nonzero_count']} 笔）；待核 **{m['unverified_count']}** 笔、"
                              f"合计净 **{_n(m['unverified_net'], sign=True)}**"
                              + (f"（{', '.join(m['unverified_symbols'])}）" if m["unverified_symbols"] else "")),
        ("持仓时长中位数 / 最长", f"{_n((m['median_hold_seconds'] or 0) / 60, 1)} 分钟（{_n(m['median_hold_seconds'], 0)} 秒）/ "
                                  f"{_n(m['max_hold_seconds'], 0)} 秒（{_n((m['max_hold_seconds'] or 0) / 3600, 2)} 小时）"),
        ("最大同时持仓", f"{m['max_concurrent']} 笔"),
    ])
    out += ["", "## 3. 退出原因", ""]
    rows = [(x["reason"], f"{x['count']:,}", _n(x["net"], sign=True), _p(x["win_rate_pct"]), _n(x["fees"])) for x in r["reasons"]]
    rows.append(("**合计**", f"**{m['priced']:,}**", f"**{_n(m['net'], sign=True)}**", f"**{_p(m['win_rate_pct'])}**", f"**{_n(m['fees'])}**"))
    out += _table(["退出原因", "笔数", "净盈亏", "胜率", "手续费"], ["l", "r", "r", "r", "r"], rows)
    bits = ([f"最大亏损来源「{worst['reason']}」（{worst['count']} 笔，{_n(worst['net'], sign=True)}）"] if worst and worst["net"] < 0
            else ["没有净亏损的退出原因"])
    if tp:
        bits.append(f"止盈仅 {tp['count']} 笔（{_n(tp['net'], sign=True)}）")
    bits.append(f"模拟强平 {liq['count'] if liq else 0} 笔（{_n(liq['net'] if liq else 0, sign=True)}）；"
                f"“费用待核” {m['unverified_count']} 笔（{_n(m['unverified_net'], sign=True)}）")
    out += ["", "；".join(bits) + "。", "",
            "## 4. 方向、标的与自然日", "", "### 4.1 按方向（仅描述；不能据此决定只做多/只做空）", ""]
    out += _table(["方向", "笔数", "净盈亏", "胜率", "手续费", "平均每笔"], ["l", "r", "r", "r", "r", "r"],
                  [(x["label"], f"{x['count']:,}", _n(x["net"], sign=True), _p(x["win_rate_pct"]), _n(x["fees"]), _n(x["avg_net"], sign=True))
                   for x in r["directions"]])
    out += ["", f"### 4.2 按标的（{len(r['symbols'])} 个；左列为净亏损较大者）", ""]
    syms = r["symbols"]
    pairs = [(syms[i], syms[i + 1] if i + 1 < len(syms) else None) for i in range(0, len(syms), 2)]
    out += _table(["标的", "笔数", "净盈亏", "胜率"] * 2, ["l", "r", "r", "r"] * 2,
                  [[v for x in row for v in ((x["symbol"], f"{x['count']:,}", _n(x["net"], sign=True), _p(x["win_rate_pct"])) if x
                                             else ("", "", "", ""))] for row in pairs])
    pos = [x for x in r["symbols"] if x["net"] > 0]
    bit = "为正的标的：" + "、".join(f"{x['symbol']}（{_n(x['net'], sign=True)}）" for x in pos) if pos else "没有净盈利的标的"
    if len(r["symbols"]) >= 3:
        w3 = r["symbols"][:3]
        bit += "；净亏损前三：" + "、".join(f"{x['symbol']}（{_n(x['net'], sign=True)}）" for x in w3) + f"，合计 {_n(sum(x['net'] for x in w3), sign=True)}"
    out += ["", bit + "。单轮样本内，不宜据此做标的黑名单。", "", "### 4.3 按自然日（UTC+8；按平仓时间归属）", ""]
    out += _table(["日期（UTC+8）", "笔数", "净盈亏", "胜率", "手续费", "多 / 空"], ["l", "r", "r", "r", "r", "r"],
                  [(x["date"], f"{x['count']:,}", _n(x["net"], sign=True), _p(x["win_rate_pct"]), _n(x["fees"]),
                    f"{x['longs']} / {x['shorts']}") for x in r["days"]])
    if r["days"]:
        best = max(r["days"], key=lambda x: (x["net"], x["date"]))
        out += ["", f"{len(r['days'])} 个自然日中 {sum(x['net'] < 0 for x in r['days'])} 个为负收益；最佳自然日 {best['date']} "
                    + ("也仅为 " if best["net"] < 0 else "为 ") + f"{_n(best['net'], sign=True)}（{best['count']} 笔）"
                    + ("，本轮没有正收益自然日。" if best["net"] < 0 else "。")]
    out += ["", "## 5. 心跳、采样断档与资金费", "",
            f"- **心跳中断计数：** `trial.gaps = {g['heartbeat_gap_count']}` 是引擎对相邻 step 心跳间隔 >{g['threshold_seconds']}s 的计数。"
            "账本只存这一计数和末次 heartbeat，**没有逐次中断的起止日志**；无法由账本精确还原每一次中断持续多久，也不能把任何 curve 间隔直接当作心跳次数。",
            f"- **curve 采样：** {g['curve_points']:,} 个点，中位间隔 {_n(g['median_interval_seconds'], 0)} 秒；>60s 的间隔 {g['intervals_over_60s']:,} 个、"
            f">600s 的 {g['intervals_over_600s']:,} 个（合计约 {_n(g['seconds_over_600s'] / 3600, 2)}h）、>1h 的 {g['intervals_over_3600s']:,} 个"
            f"（合计约 {_n(g['seconds_over_3600s'] / 3600, 2)}h）；"
            + (f"最大间隔 {g['longest']['seconds']:,} 秒（{_n(g['longest']['hours'])}h）。" if g["longest"] else "点不足以计算间隔。")
            + " **这些是状态写入的采样差，不是心跳中断次数**；两者含义和数量都不同，不能混用。"]
    if flat:
        slow = (flat["median_interval_seconds"] is not None and g["median_interval_seconds"] is not None
                and flat["median_interval_seconds"] > g["median_interval_seconds"] * 2)
        out.append(f"- **最长空仓/无成交活动窗口：** 按开平仓事件计 **{_n(flat['hours'], 2)}h**（{_bj(flat['from'])} → {_bj(flat['to'])}，UTC+8），"
                   f"窗内新开仓 {flat['opened_inside']} 笔、平仓 {flat['closed_inside']} 笔；curve 仍有 {flat['curve_points']} 个采样点，"
                   f"中位间隔 {_n(flat['median_interval_seconds'], 1)} 秒"
                   + ("（明显慢于正常节奏：并非完全没有心跳，而是运行/行情节奏退化）" if slow else "")
                   + "。账本无法证明它对应单次心跳中断还是行情 stale/其他故障。")
    if g["large_gaps"]:
        out += ["", f"### 5.1 超过 1 小时的 curve 采样断档（{len(g['large_gaps'])} 段）", "",
                "“断档结束时仍持有”= 开仓 ≤ 断档终点 ≤ 平仓；净盈亏为对应交易 `net`。", ""]
        out += _table(["采样断档（UTC+8）", "时长", "断档结束时仍持有的仓位（净盈亏，USDT）"], ["l", "r", "l"], [
            (f"{_bj(gap['from'], True)} → {_bj(gap['to'], True)}", f"{_n(gap['hours'])}h",
             "、".join(f"{x['symbol']} {_n(x['net'], sign=True)}"
                       + ("（强平）" if x["reason"] == "模拟强平" else "（费用待核）" if "费用待核" in x["reason"] else "")
                       for x in gap["trades"]) or "无") for gap in g["large_gaps"]])
        lg = g["longest"]
        if lg and lg["trades"]:
            out += ["", f"最长断档（{_n(lg['hours'])}h）结束时有 {len(lg['trades'])} 笔持仓："
                        + "、".join(f"{x['symbol']}（{_n(x['net'], sign=True)}，{x['reason']}）" for x in lg["trades"])
                        + f"，合计 {_n(lg['net'], sign=True)}。**无法还原断档期间的真实价格路径**，因此无法判断止损/止盈/强平/资金费本应何时触发；"
                          "这些仓位的成交价与盈亏具有不确定性。"]
    liq_rows = [x for gap in g["large_gaps"] for x in gap["trades"] if x["reason"] == "模拟强平"]
    if liq is not None:
        if liq_rows:
            para = (f"**强平说明：** 本轮 {liq['count']} 笔模拟强平合计 {_n(liq['net'], sign=True)}，其中 **{len(liq_rows)} 笔发生在 >1h 采样断档结束后的恢复报价**："
                    + "、".join(f"{x['symbol']}（{_n(x['net'], sign=True)}）" for x in liq_rows)
                    + "。强平价由恢复后的报价/标记价判断；模型用“保证金 + 入场手续费”近似强平损失。无法判断断档期间是否早已触及强平价，真实强平可能更早、损失也可能不同。")
        else:
            para = f"**强平说明：** 本轮 {liq['count']} 笔模拟强平合计 {_n(liq['net'], sign=True)}；强平仍按恢复后的下一报价近似。"
        if (m["max_hold_seconds"] or 0) > 1800:
            para += f" **超时也只在恢复后检查：** 最长持仓 {_n(m['max_hold_seconds'] / 60, 1)} 分钟，超过 30 分钟名义 HOLD 上限；断档使名义上限不是硬约束。"
        out += ["", para]
    out += ["", f"**资金费未完整计提：** `trades.funding` 合计 {_n(m['funding'])}（非零 {m['funding_nonzero_count']} 笔）；全轮跨过 `funding_at` 的已平仓交易 "
                f"{m['crossed_funding_count']} 笔，其中 {m['unverified_count']} 笔标记“跨资金费时点 · 费用待核”"
                f"（{', '.join(m['unverified_symbols']) if m['unverified_symbols'] else '—'}，合计净 {_n(m['unverified_net'], sign=True)}）仍按 0 计提。"
                "**资金费未完整计提，模拟结果存在不确定性**——真实资金费可能让这些持仓的盈亏进一步变化，方向与幅度无法从账本得知。"]
    out += ["", "## 6. 事后敏感性与限制（探索性；必须先读）", "",
            "以下敏感性均为**同一轮样本内的事后**切分（未预先注册），存在选择/前视偏差；不能作为下一轮参数、标的黑名单或方向选择的依据。", ""]
    out += _table(["口径", "净盈亏", "收益率"], ["l", "r", "r"],
                  [(x["label"], _n(x["net"], sign=True), _p(x["return_pct"], sign=True)) for x in r["sensitivity"]])
    out += [""]
    if r["warnings"]:
        out += ["**本轮账本告警：** " + " ".join(f"({i}) {w}" for i, w in enumerate(r["warnings"], 1)), ""]
    out += [f"{i}. {text}" for i, text in enumerate(r["limitations"], 1)]
    lag = t["heartbeat_lag_seconds"]
    lag_txt = f"末次心跳晚于 end {_n(lag / 60, 1)} 分钟" if lag is not None and lag > 0 else "末次心跳未晚于 end"
    out += ["", "## 7. 下一轮建议（只做基础设施/可靠性/风险披露；不据此轮调参）", "",
            "- **先归档旧轮再启动，不把这轮结果当调参依据。** 对新轮/归档账本用 `python3 -m btc_event_bot.simulation_report` 只读生成报告；"
            "启动前冻结 `TRIAL_SPEC`、主要指标口径与样本边界，避免看到结果后再改口径。",
            "- **把心跳/断档变成可观测数据。** 记录每次 >15s 心跳间隔的起止、恢复延迟与当时报价年龄；分别统计心跳中断与行情 stale；"
            f"报告和看板把 `gaps` 与 `curve` 采样断档分列；为长断档/空仓设告警（本轮最长采样断档 {_n(g['longest']['hours']) if g['longest'] else '—'}h、"
            f"最长空仓 {_n(flat['hours']) if flat else '—'}h、{lag_txt}）。对“断档恢复后的首个报价”显式定义止损/止盈/强平/超时处理，"
            "单列受影响仓位并保留“真实路径未知”的说明。这是披露与模拟保真度，不是根据本轮结果调参。",
            "- **资金费单独核算与待核清单。** 记录是否跨资金费时点、费率与应计金额；无法确认时单列“待核”"
            f"（本轮 {m['unverified_count']} 笔、净 {_n(m['unverified_net'], sign=True)}）；不要把 `funding=0` 当作真实成本。",
            "- **诚实披露。** 新轮报告继续保留单轮、后验、非前瞻警示与成本/滑点/强平近似说明；没有多轮独立样本前，不宣称策略有效，也不据此加杠杆。",
            "", "---", "", "**复现与口径**", "",
            f"- 数据指纹：SHA-256 `{r['ledger']['sha256']}`；最后修改 {_bj(r['ledger']['mtime'])}（UTC+8）；{r['ledger']['bytes']:,} 字节。"
            "工具以 SQLite URI `mode=ro` 打开并设置 `PRAGMA query_only=ON`，不写库；只对已结束/已归档轮次生成报告。"
            "重生成：`python3 -m btc_event_bot.simulation_report --db <账本或归档副本> --output <报告.md>`；JSON 加 `--json`。"
            "默认 `--db` 取 `storage.DEFAULT_INDEX_DB` 派生的 `.okx72.sqlite3`，若不存在则回退到 `storage.LOCAL/btc-index.okx72.sqlite3`。",
            "- 口径：交易数=有效 `net` 的已平仓交易；胜率=wins/有效已平仓数（含平局）；gross profit/loss=盈利/亏损交易的 `net` 之和；PF=GP/|GL|；"
            "payoff=avg win/|avg loss|；自然日按平仓时间归 UTC+8；最大回撤优先 `trial.max_dd`，并列 curve 采样复算；`funding` 仅反映账本已计提值。"
            "单轮 72h 后验审计，不是前瞻业绩；不能用一轮结果证明策略有效或无效，不构成投资建议或加杠杆建议。"]
    return "\n".join(out) + "\n"
def main(argv=None):
    parser = argparse.ArgumentParser(description="只读生成 OKX 72h 模拟账本审计报告（Markdown / JSON）。")
    parser.add_argument("--db", type=Path, default=None, help="账本 SQLite 路径；默认取 storage.DEFAULT_INDEX_DB 派生的 .okx72.sqlite3")
    parser.add_argument("--json", action="store_true", help="输出 JSON 而不是 Markdown")
    parser.add_argument("--output", type=Path, default=None, help="写入文件；不指定时打印到 stdout")
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db)
        payload = (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
                   if args.json else render_markdown(report).rstrip("\n"))
    except (ReportError, sqlite3.Error, OSError, ValueError) as exc:
        print(f"报告生成失败：{exc}", file=sys.stderr)
        return 2
    if args.output is not None:
        output = Path(args.output).expanduser()
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(payload + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"写入报告失败：{output}（{exc}）", file=sys.stderr)
            return 2
        print(f"已生成{'JSON' if args.json else '审计报告'}：{output}")
    else:
        print(payload)
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
