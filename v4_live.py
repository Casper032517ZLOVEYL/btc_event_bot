"""Paper-only V4 execution, without research dependencies or private APIs."""

from .v34_live import FlowMonitor
from .v33_policy import group
from .v4_policy import context, confirmed, Limits, risk_terms, sizing
from .v4_frozen import forecast
from .v3_policy import adverse, entry_filter, microstructure
from .okx_swaps import SYMBOLS
from .swap_paper import FEE


class Monitor(FlowMonitor):
    def __init__(self, policy=None):
        super().__init__()
        self.signal_factory = lambda *args: None
        self.build = policy.context if policy else context
        self.confirm = policy.confirmed if policy else confirmed
        self.with_settled = hasattr(policy, "published")
        self.settled = {}

    def _load(self, inst, end, tick):
        if self.with_settled:
            from .market import request_json

            stamp = ((end - 300) // 28800) * 28800
            if stamp not in self.settled.get(inst, {}):
                result = request_json(
                    "https://www.okx.com/api/v5/public/funding-rate-history?instId="
                    + inst + "&limit=3", timeout=5
                )
                with self.lock:
                    self.settled[inst] = {
                        int(r["fundingTime"]) // 1000: float(r["realizedRate"])
                        for r in result["data"] if r["instId"] == inst and r.get("realizedRate")
                    }
        super()._load(inst, end, tick)

    def _align(self, inst, end, bars):
        self.closed_history[SYMBOLS[inst]] = (end, bars)
        self.plans[inst].pop("v3", None)
        if any(self.closed_history.get(k, (0,))[0] != end for k in SYMBOLS.values()):
            return
        histories = {k: v[1][-49:] for k, v in self.closed_history.items()}
        for key, sym in SYMBOLS.items():
            if key in self.plans and self.plans[key]["until"] == end + 300:
                ctx = self.build(
                    sym, self.closed_history[sym][1], self.ticks[key], histories, histories["BTC"],
                    **({"settled": self.settled.get(key, {})} if self.with_settled else {})
                )
                self.plans[key]["v3"] = ctx

    def decision(self, inst, ctx, now):
        s = ctx[0]
        cut = s.at + 10
        if not cut <= now < cut + 35 or self.warm.get(inst, now) > cut - 60:
            return None
        if self.decisions.get(inst, (None,))[0] != cut:
            if now >= cut + 1:
                return None
            history = self.books.get(inst, ())
            snaps = [
                next((r for r in reversed(history) if r[0] < i * 1000), None)
                for i in range(cut - 60, cut + 1)
            ]
            vols = [v for v in self.volumes.get(inst, ()) if cut - 30 <= v[0] < cut]
            choice = None
            if vols and all(r and 0 < (cut - 60 + i) * 1000 - r[0] < 5000 for i, r in enumerate(snaps)):
                choice = self.confirm(
                    ctx,
                    snaps[-5:],
                    sum(v[1] for v in vols),
                    sum(v[2] for v in vols),
                    snaps[0],
                    self.ticks[inst],
                )
            self.decisions[inst] = (cut, choice, now)
        _, choice, observed = self.decisions[inst]
        return choice if now >= cut + 1 and self.quotes.get(inst, {}).get("at", 0) > observed else None


def proposal(r, model, now, pending):
    s = r["v3"]
    if s.symbol != r["symbol"] or not s.at + 11 <= now < s.at + 45 or not s.at + 10 < r["at"] <= now:
        return "等待确认后的报价"
    if not r.get("warm") or not microstructure(s, r):
        return "等待盘口和资金费确认"
    f = forecast(model, s)
    if not f or not f["allowed"]:
        return "收益或早期止损风险未通过"
    d = s.side
    tick = r["tick"]
    px = adverse(r["ask" if d > 0 else "bid"], d, tick)
    if model["execution"] == "limit":
        resting = pending.get(s.symbol)
        if not resting or resting[0] != s.at:
            resting_px = r["bid" if d > 0 else "ask"]
            if now < s.at + 14 and entry_filter(s, resting_px, r.get("funding_at") or 0):
                pending[s.symbol] = (s.at, now, resting_px)
            return "等待挂单穿价"
        _, placed, price = resting
        if now > placed + 30 or r["at"] <= placed or d * (price - px) < tick * 0.999999:
            return "未穿价或挂单过期"
        px = price
    elif now >= s.at + 14:
        return "市价确认已过期"
    if not entry_filter(s, px, r.get("funding_at") or 0):
        return "价格偏离或临近资金费"
    terms_for = risk_terms
    if model.get("version") in (6, 7, 8):
        from .v6_policy import risk_terms as terms_for
    terms = terms_for(s, px, tick)
    if not terms or (px - r["mark"]) * d / px + 2 * FEE >= 1 / terms[1] - terms[2]:
        return "模拟强平距离不足"
    return f["expected"], px


def restore(db, cfg, done):
    l = Limits()
    l.peak = cfg["peak"]
    l.halted = bool(cfg["halted"])
    l.last = {(t["symbol"], t["side"]): t["closed"] for t in reversed(done)}
    row = db.execute("SELECT day,base,paused FROM v4_daily WHERE id=1").fetchone()
    if row:
        l.day, l.base, l.paused = row
    return l


def size(s, px, spec, depth, cash, free, positions, *, engine=None):
    terms_for = engine.risk_terms if engine else risk_terms
    quantity = engine.sizing if engine else sizing
    reserved = 0.0
    for p in positions:
        terms = terms_for(p.signal, p.entry, p.tick)
        if not terms:
            return None
        reserved += terms[0] * p.left
    return quantity(s, px, spec, min(depth, s.features[-1]), cash, free, reserved)
