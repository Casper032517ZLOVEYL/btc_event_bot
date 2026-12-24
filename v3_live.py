"""Versioned OKX paper ledger. The research command never opens the active wallet."""

import argparse
import hashlib
from contextlib import closing
from dataclasses import asdict
import json
import threading
import time

from .okx_swaps import SwapMonitor, SYMBOLS
from .swap_paper import Paper, TIERS, FEE, MAX_POSITIONS, stats
from .v3_history import ROOT
from .v35_policy import AdaptivePosition, MODE as ADAPTIVE, TARGET as ADAPTIVE_TARGET
from .v3_policy import (
    Position,
    RiskLimits,
    Signal,
    adverse,
    accept,
    size_for,
    microstructure,
    entry_filter,
    evaluate_signal,
)


def load_position(payload):
    obj = json.loads(payload)
    obj["signal"] = Signal(**obj["signal"])
    cls = AdaptivePosition if obj["mode"] == ADAPTIVE else Position
    if obj["mode"] == "runner":
        from .v4_policy import Runner

        cls = Runner
    if obj["mode"].startswith("hold"):
        from .v6_policy import ProtectedRunner, minutes

        minutes(obj["mode"])
        cls = ProtectedRunner
    return cls(**obj)


def proposal(r, model, now):
    s = r.get("v3")
    if not s or s.symbol != r["symbol"] or not s.at <= r["at"] < s.at + 60 or not s.at <= now < s.at + 60:
        return "非入场时段或方向未确认"
    if model.get("target") in ("orderflow_net_r", ADAPTIVE_TARGET):
        from .v34_policy import expected_net, style

        if (
            s.symbol not in model["universe"]
            or not s.at + 11 <= now < s.at + 14
            or not s.at + 10 < r["at"] <= now
            or style(s) not in model["models"]
        ):
            return "等待已验证策略与确认后的新报价"
        ev = expected_net(model["models"][style(s)], s)
        if ev <= 0:
            return f"估计扣费收益 {ev:.3f} R"
    elif model.get("target") in ("net_r", "pullback_net_r", "context_net_r"):
        if model["target"] == "context_net_r":
            from .v33_policy import expected_net
        elif model["target"] == "pullback_net_r":
            from .v32_policy import expected_net
        else:
            from .v31_factors import expected_net

        ev = expected_net(model, s)
        if ev <= 0:
            return f"估计扣费收益 {ev:.3f} R"
    else:
        prob, required, ev = evaluate_signal(model, s)
        if ev <= 0:
            return f"扣费期望非正 · {prob:.2%} / 保本 {required:.2%}"
    if not r.get("warm") or not microstructure(s, r):
        return "等待连续报价、主动成交与盘口确认"
    px = adverse(r["ask" if s.side > 0 else "bid"], s.side, r["tick"])
    if model.get("target") in ("pullback_net_r", "context_net_r"):
        from .v32_policy import crossed, limit

        if not crossed(s, r["ask" if s.side > 0 else "bid"], r["tick"]):
            return "等待报价穿过回踩限价"
        if abs(px - s.anchor) > s.distance * 0.25:
            return "价格偏离"
        px = limit(s, r["tick"])
    if not entry_filter(s, px, r.get("funding_at") or 0):
        return "价格偏离或临近资金费结算"
    lev, mmr = TIERS.get(s.symbol, (5, 0.03))
    if (px - r["mark"]) * s.side / px + 2 * FEE >= 1 / lev - mmr:
        return "标记价接近模拟强平"
    return ev, px


def mark_position(trade, p, r):
    px = adverse(r["bid" if p.signal.side > 0 else "ask"], -p.signal.side, p.tick)
    pnl = p.net + ((px - p.entry) * p.signal.side - (px + p.entry) * FEE) * p.left
    return dict(
        trade,
        qty=p.left,
        margin=p.left * p.entry / trade["leverage"],
        stop=p.stop,
        current=px,
        mark=r.get("mark"),
        floating=pnl,
    )


class V3Paper(Paper):
    def __init__(self, path, model, now=None):
        super().__init__(path, now)
        self.model = model
        self.v4 = model.get("version") in (4, 5, 6, 7, 8)
        self.engine = None
        if model.get("version") in (6, 7, 8):
            from . import v6_policy

            self.engine = v6_policy
        with closing(self.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS v3_active (id INTEGER PRIMARY KEY, payload TEXT)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS v3_limits (id INTEGER PRIMARY KEY, losses INTEGER, resume REAL, model TEXT)"
            )
            if self.v4:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS v4_daily (id INTEGER PRIMARY KEY, day INTEGER, base REAL, paused INTEGER)"
                )
            snapshot = json.dumps(model, sort_keys=True, allow_nan=False)
            db.execute("INSERT OR IGNORE INTO v3_limits VALUES (1,0,0,?)", (snapshot,))
            if db.execute("SELECT model FROM v3_limits").fetchone()[0] != snapshot:
                raise ValueError("Model differs from the one frozen for this trial")
        self.last_tick = {}

    def step(self, db, rows, now):
        market = {r["symbol"]: r for r in rows if r.get("expires_at", 0) > now and -1 <= now - r["at"] < 5}
        with db:
            db.execute("BEGIN IMMEDIATE")
            cfg = db.execute("SELECT * FROM trial").fetchone()
            if cfg["heartbeat"] and now < cfg["heartbeat"]:
                raise ValueError("Out-of-order trial clock")
            limits = RiskLimits()
            limits.losses, limits.resume = db.execute("SELECT losses,resume FROM v3_limits").fetchone()
            ended = now >= self.end
            gap = bool(cfg["heartbeat"] and now - cfg["heartbeat"] > 15)
            active = db.execute(
                """SELECT t.*,v.payload FROM trades t LEFT JOIN v3_active v
                ON t.id=v.id WHERE closed IS NULL ORDER BY t.id"""
            ).fetchall()
            positions = []
            opened = []
            stale = False
            changed = False
            for trade in active:
                t = dict(trade)
                p = load_position(t.pop("payload"))
                sym = t["symbol"]
                r = market.get(sym)
                if not r or r["at"] < t["opened"] - 1:
                    stale = True
                    positions.append(p)
                    opened.append(dict(t, qty=p.left, margin=p.left * p.entry / t["leverage"]))
                    continue
                if r.get("funding_at") and r["funding_at"] < t["funding_at"]:
                    t["funding_at"] = r["funding_at"]
                    db.execute("UPDATE trades SET funding_at=? WHERE id=?", (t["funding_at"], t["id"]))
                d = p.signal.side
                px = r["bid" if d > 0 else "ask"]
                mark = r.get("mark") or px
                forced = (
                    "试验到期"
                    if ended
                    else (
                        "风险暂停"
                        if cfg["halted"]
                        else (
                            "资金费前退出"
                            if now >= min(t["funding_at"], r.get("funding_at") or t["funding_at"]) - 60
                            else None
                        )
                    )
                )
                if p.entry / t["leverage"] + d * (mark - p.entry) <= mark * (t["mmr"] + FEE):
                    p.fees += p.left * p.entry * FEE
                    p.net -= p.left * p.entry * (1 / t["leverage"] + FEE)
                    result = (mark, "模拟强平")
                else:
                    result = p.advance(now, px, px, px, px, force=forced)
                if result:
                    exit_px, reason = result
                    if now >= t["funding_at"]:
                        reason += " · 费用待核"
                    db.execute(
                        "UPDATE trades SET closed=?,exit=?,net=?,fees=?,reason=?,stop=? WHERE id=?",
                        (now, exit_px, p.net, p.fees, reason, p.stop, t["id"]),
                    )
                    db.execute("DELETE FROM v3_active WHERE id=?", (t["id"],))
                    limits.settled(now, p.net)
                    changed = True
                    continue
                payload = json.dumps(asdict(p), allow_nan=False)
                if payload != trade["payload"]:
                    db.execute("UPDATE v3_active SET payload=? WHERE id=?", (payload, t["id"]))
                    t["take"] = getattr(p, "target", t["take"])
                    db.execute("UPDATE trades SET stop=?,take=? WHERE id=?", (p.stop, t["take"], t["id"]))
                positions.append(p)
                opened.append(mark_position(t, p, r))
                stale = stale or not r.get("mark")
            done = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM trades WHERE closed IS NOT NULL ORDER BY closed DESC,id DESC"
                )
            ]
            totals = stats(done)
            balance = self.principal + totals["net"]
            equity = balance + sum(t.get("floating", 0) for t in opened)
            pending = sum("费用待核" in t["reason"] for t in done)
            halted = bool(cfg["halted"] or pending or (not stale and equity <= 0.8 * self.principal))
            if self.v4:
                from . import v4_live
                from .v4_policy import Runner

                risk = v4_live.restore(db, cfg, done)
                risk.losses, risk.resume = limits.losses, limits.resume
                limits = risk
                if not stale:
                    limits.observe(now, equity)
                    halted = halted or limits.halted
            if gap:
                self.pending.clear()
                self.last_tick.clear()
                limits.resume = max(limits.resume, now + 30)
            candidates = []
            reasons = {}
            for sym, r in market.items():
                if ended or stale or halted or not r.get("v3"):
                    continue
                if now < limits.resume:
                    reasons[sym] = "连续亏损，暂停开仓"
                    continue
                plan = (
                    v4_live.proposal(r, self.model, now, self.pending)
                    if self.v4
                    else proposal(r, self.model, now)
                )
                if isinstance(plan, str):
                    reasons[sym] = plan
                elif sym in self.last_tick and 0 < r["at"] - self.last_tick[sym] < 5:
                    candidates.append((plan[0], sym, plan[1]))
            for ev, sym, entry in sorted(candidates, key=lambda c: (-c[0], c[1])):
                r = market[sym]
                s = r["v3"]
                if not limits.allowed(now, s, positions):
                    reasons[sym] = "持仓或方向限制"
                    continue
                if db.execute("SELECT 1 FROM trades WHERE symbol=? AND period=?", (sym, s.at)).fetchone():
                    continue
                free = min(balance, equity) - sum(t["margin"] + t["entry"] * t["qty"] * FEE for t in opened)
                spec = dict(tickSz=r["tick"], ctVal=r["contract"], lotSz=r["lot"], minSz=r["minimum"])
                depth = r["ask_size" if s.side > 0 else "bid_size"]
                if self.model.get("target") in (
                    "pullback_net_r",
                    "context_net_r",
                    "orderflow_net_r",
                    ADAPTIVE_TARGET,
                ):
                    depth = min(depth, s.features[-1])
                terms = (
                    v4_live.size(s, entry, spec, depth, min(balance, equity), free, positions,
                                 engine=self.engine)
                    if self.v4
                    else None
                )
                qty = (
                    (terms[0] if terms else 0)
                    if self.v4
                    else size_for(s, entry, spec, min(balance, equity), free, depth)
                )
                if qty <= 0:
                    reasons[sym] = "风险预算、模拟强平距离或深度不足"
                    continue
                lev, mmr = TIERS.get(sym, (5, 0.03))
                cls = AdaptivePosition if self.model["mode"] == ADAPTIVE else Position
                if self.v4:
                    _, lev, mmr, _ = terms
                    cls = Runner if self.model["mode"] == "runner" else Position
                if self.engine:
                    p = self.engine.ProtectedRunner.create(
                        s, entry, qty, spec, self.model["mode"], r["funding_at"]
                    )
                else:
                    p = cls.open(s, entry, qty, spec, self.model["mode"])
                cur = db.execute(
                    """INSERT INTO trades(symbol,period,side,opened,qty,leverage,entry,margin,stop,take,mmr,funding_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sym,
                        s.at,
                        s.side,
                        now,
                        qty,
                        lev,
                        entry,
                        qty * entry / lev,
                        p.stop,
                        getattr(p, "target", entry + 2 * s.side * s.distance),
                        mmr,
                        r["funding_at"],
                    ),
                )
                db.execute(
                    "INSERT INTO v3_active VALUES(?,?)",
                    (cur.lastrowid, json.dumps(asdict(p), allow_nan=False)),
                )
                t = dict(db.execute("SELECT * FROM trades WHERE id=?", (cur.lastrowid,)).fetchone())
                positions.append(p)
                opened.append(mark_position(t, p, r))
                equity += opened[-1]["floating"]
                if self.v4:
                    limits.observe(now, equity)
                    halted = halted or limits.halted
                changed = True
            for sym, reason in reasons.items():
                db.execute("INSERT OR IGNORE INTO skips VALUES(?,?,?)", (sym, market[sym]["v3"].at, reason))
            if self.v4 and not stale:
                db.execute(
                    "INSERT OR REPLACE INTO v4_daily VALUES(1,?,?,?)",
                    (limits.day, limits.base, limits.paused),
                )
                if limits.paused:
                    limits.resume = max(limits.resume, ((now + 28800) // 86400 + 1) * 86400 - 28800)
            peak = cfg["peak"] if stale else max(cfg["peak"], equity)
            if self.v4 and not stale:
                peak = max(peak, limits.peak)
            dd = cfg["max_dd"] if stale else max(cfg["max_dd"], 1 - equity / peak)
            if not stale and (ended or changed or int(now) // 60 != int(cfg["heartbeat"] or 0) // 60):
                db.execute("INSERT OR REPLACE INTO curve VALUES(?,?)", (int(now), equity))
            gaps = cfg["gaps"] + int(gap)
            db.execute(
                "UPDATE trial SET peak=?,max_dd=?,halted=?,heartbeat=?,gaps=?",
                (peak, dd, halted, now, gaps),
            )
            db.execute("UPDATE v3_limits SET losses=?,resume=?", (limits.losses, limits.resume))
            view = dict(
                strategy=(
                    f"V{self.model['version']}"
                    if self.v4
                    else {
                        "net_r": "V3.1",
                        "pullback_net_r": "V3.2",
                        "context_net_r": "V3.3",
                        "orderflow_net_r": "V3.4",
                        ADAPTIVE_TARGET: "V3.5",
                    }.get(self.model.get("target"), "V3")
                ),
                unverified=pending,
                start=self.start,
                end=self.end,
                as_of=now,
                principal=self.principal,
                max_positions=MAX_POSITIONS,
                balance=balance,
                equity=None if stale else equity,
                peak=peak,
                drawdown=dd,
                halted=halted,
                gaps=gaps,
                fees=sum(t["fees"] for t in done) + sum(p.fees for p in positions),
                margin=sum(t["margin"] for t in opened),
                positions=opened,
                history=done[:30],
                reasons=reasons,
                groups=[
                    dict(
                        symbol=s,
                        leverage=TIERS.get(s, (5,))[0],
                        **stats([p for p in done if p["symbol"] == s]),
                    )
                    for s in SYMBOLS.values()
                ],
                directions=[
                    dict(symbol=name, **stats([p for p in done if p["side"] == d]))
                    for name, d in (("做多", 1), ("做空", -1))
                ],
                status=(
                    "待报价"
                    if stale
                    else (
                        "已结束"
                        if ended
                        else (
                            "风控暂停"
                            if halted
                            else (
                                "连续亏损冷却"
                                if now < limits.resume
                                else "运行中" if market else "行情同步中"
                            )
                        )
                    )
                ),
                **totals,
            )
        self.last_tick = {sym: r["at"] for sym, r in market.items()}
        with self.lock:
            self.view = view
        return ended and not opened


def approved_trial(path, bundle):
    if bundle.get("model", {}).get("version") in (4, 5, 6, 7, 8):
        from .v4_release import approved

        version = bundle["model"]["version"]
        if not approved(bundle):
            raise ValueError(f"V{version} validation failed")
        return V3Paper(path.with_suffix(f".okx-v{version}-" + bundle["model_id"] + ".sqlite3"), bundle["model"])
    report, model = bundle["report"], bundle["model"]
    if (
        not report["passed"]
        or not accept(report)
        or model["version"] != 3
        or model["cutoff"] != report["cutoff"]
        or model["choice"] != report["choice"]
    ):
        raise ValueError("V3 validation failed, wallet unchanged")
    version = {
        "net_r": "v31",
        "pullback_net_r": "v32",
        "context_net_r": "v33",
        "orderflow_net_r": "v34",
        ADAPTIVE_TARGET: "v35",
    }.get(model.get("target"), "v3")
    if version == "v35":
        from .v35_policy import validated

        if not validated(report, model):
            raise ValueError("V3.5 validation failed, wallet unchanged")
    if version == "v34":
        from .v34_policy import validated

        if not validated(report, model):
            raise ValueError("V3.4 validation failed, wallet unchanged")
    if version == "v33":
        from .v33_policy import validated

        if not validated(report, model):
            raise ValueError("V3.3 validation failed, wallet unchanged")
    if version == "v32":
        from .v32_policy import validated

        if not validated(report, model):
            raise ValueError("V3.2 validation failed, wallet unchanged")
    return V3Paper(path.with_suffix(f".okx-{version}-{model['cutoff']}.sqlite3"), model)


def monitor_for(model):
    if model.get("version") == 8:
        from .v4_live import Monitor
        from . import v8_policy

        return Monitor(v8_policy)
    if model.get("version") == 7:
        from .v4_live import Monitor
        from . import v7_policy

        return Monitor(v7_policy)
    if model.get("version") == 6:
        from .v4_live import Monitor
        from . import v6_policy

        return Monitor(v6_policy)
    if model.get("version") == 5:
        from .v4_live import Monitor
        from . import v5_policy

        return Monitor(v5_policy)
    if model.get("version") == 4:
        from .v4_live import Monitor

        return Monitor()
    if model.get("target") in ("orderflow_net_r", ADAPTIVE_TARGET):
        from .v34_live import FlowMonitor

        return FlowMonitor()
    if model.get("target") in ("pullback_net_r", "context_net_r"):
        from .v32_policy import signal

        return SwapMonitor(
            v3=True, signal_factory=signal, market_context=model["target"] == "context_net_r"
        )
    if model.get("target") == "net_r":
        from .v31_factors import signal

        return SwapMonitor(v3=True, signal_factory=signal)
    return SwapMonitor(v3=True)


def shadow(folder, seconds):
    model = json.loads((folder / "model.json").read_text())
    m = monitor_for(model)
    stop = threading.Event()
    for worker in (m.refresh, m.run):
        threading.Thread(target=worker, args=(stop,), daemon=True).start()
    try:
        tag = hashlib.sha256(json.dumps(model, sort_keys=True).encode()).hexdigest()[:16]
        paper = V3Paper(folder / f"shadow-{tag}.sqlite3", model)
        with closing(paper.connect()) as db:
            for i in range(seconds):
                rows = m.state()
                if paper.step(db, rows, time.time()):
                    break
                if (i + 1) % 10 == 0:
                    print(
                        json.dumps(
                            dict(
                                quotes=sum("at" in r for r in rows),
                                flow=sum("flow" in r for r in rows),
                                warm=sum(bool(r.get("warm")) for r in rows),
                                signals=sum(bool(r.get("v3")) for r in rows),
                                state=paper.state()["status"],
                                positions=len(paper.state()["positions"]),
                                reasons=paper.state()["reasons"],
                            ),
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
                stop.wait(1)
    finally:
        stop.set()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--end", type=int, required=True)
    parser.add_argument("--seconds", type=int, default=90)
    args = parser.parse_args()
    shadow(ROOT / f"bars-{args.end}-28", args.seconds)
