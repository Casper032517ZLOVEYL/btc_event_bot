"""Record Gate paper entries and segregate settled cash above the wallet cap."""

import json
import time
from contextlib import closing
from dataclasses import replace
from decimal import Decimal

from .gate_congestion import congestion_reader
from .gate_model import model_probability
from .gate_stake import BUDGET, STAKE, reprice_preview
from .gate_twap import MODEL_STAGES, MODEL_VERSION, PERIOD, TWAP_WINDOW, stored
from .gate_walk_forward import display_stats, profit_stats
from .signals import MIN_ENTRY_USDT

MIDDLE = MODEL_STAGES[1]
BASE_STAKE = Decimal(MIN_ENTRY_USDT)
BASE_EDGE = Decimal("0.01")
WALLET_CAP = Decimal(25)
RAISED_STAKE = Decimal(7)
RAISE_CONFIDENCE = Decimal("0.65")
RAISE_EDGE = Decimal("0.05")
SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_paper_run (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gate_paper_entries (
    start INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    at INTEGER NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('up', 'down')),
    cost TEXT NOT NULL,
    topup TEXT NOT NULL,
    payout TEXT NOT NULL,
    probability REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS gate_paper_wallet_transfers (
    id INTEGER PRIMARY KEY,
    at INTEGER NOT NULL,
    amount TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('opening', 'settlement'))
);
CREATE TABLE IF NOT EXISTS gate_paper_progress (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    start INTEGER NOT NULL,
    at INTEGER NOT NULL,
    reason TEXT NOT NULL
);
"""
ENTRIES = """
SELECT e.*, r.official_outcome, r.settled_at
FROM gate_paper_entries e JOIN gate_public_rounds r USING (event_id, start)
ORDER BY e.start DESC
"""
TRANSFERS = "SELECT id, at, amount, reason FROM gate_paper_wallet_transfers WHERE at<=? ORDER BY id DESC"


def paper_order(preview, side, confidence, cash, congestion):
    probability = Decimal(str(confidence))
    if cash >= BUDGET and congestion in ("away", "moving") and probability >= RAISE_CONFIDENCE:
        quotes = reprice_preview(preview, RAISED_STAKE)
        if quotes:
            payout, available = quotes[side]
            if available and probability - RAISED_STAKE / Decimal(payout) >= RAISE_EDGE:
                return (RAISED_STAKE, payout), None
    quotes = reprice_preview(preview, BASE_STAKE)
    if cash < BASE_STAKE:
        return None, "可用余额不足"
    if not quotes or not quotes[side][1]:
        return None, "5 USDT 预览未满足最小数量或盘口深度"
    payout = quotes[side][0]
    if (probability - BASE_EDGE) * Decimal(payout) <= BASE_STAKE:
        return None, f"含费优势不足，模型概率与含费保本胜率之差须大于 {BASE_EDGE * 100:.0f} 个百分点"
    return (BASE_STAKE, payout), None


def account(rows, now, transfers=()):
    cash = BUDGET
    reserved = topups = Decimal(0)
    closed, funding, recent = [], [], []
    topup_count = 0
    for row in rows:
        cost, deposit = Decimal(row["cost"]), Decimal(row["topup"])
        cash += deposit - cost
        if deposit:
            topups += deposit
            topup_count += 1
            funding.append((row["at"], 0, deposit))
        actual, settled_at = row["official_outcome"], row["settled_at"]
        hit = pnl = None
        if actual in ("Up", "Down") and settled_at is not None and row["start"] + PERIOD <= settled_at <= now:
            hit = actual.lower() == row["side"]
            returned = Decimal(row["payout"]) if hit else Decimal(0)
            cash += returned
            pnl = returned - cost
            closed.append((settled_at, hit, pnl))
            funding.append((settled_at, 1, pnl))
        else:
            reserved += cost
        if len(recent) < 12:
            recent.append({**dict(row), "hit": hit, "net": float(pnl) if pnl is not None else None})

    funds = Decimal(0)
    recent_transfers = []
    for row in transfers:
        amount = Decimal(row["amount"])
        funds += amount
        funding.append((row["at"], 2, -amount))
        if len(recent_transfers) < 12:
            recent_transfers.append({**dict(row), "amount": float(amount)})
    cash -= funds

    equity, mark, peak, drawdown = BUDGET, Decimal(1), Decimal(1), Decimal(0)
    for _, kind, change in sorted(funding):
        if kind == 1 and equity > 0:
            mark *= (equity + change) / equity
            peak = max(peak, mark)
            drawdown = max(drawdown, (peak - mark) / peak)
        equity += change
    stats = display_stats(profit_stats(sorted(closed, key=lambda trade: trade[0]), stake=STAKE))
    stats["drawdown_rate"] = float(drawdown)
    return {"cash": cash, "reserved": reserved, "topups": topups, "topup_count": topup_count,
            "funds": funds, "recent_transfers": recent_transfers,
            "stats": stats, "recent": recent, "pending": len(rows) - len(closed)}


class GatePaper:
    def __init__(self, history, now=None):
        self.history = history
        with closing(history.connect()) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT OR IGNORE INTO gate_paper_run VALUES (1, ?)",
                       (int(time.time() if now is None else now),))
            self.enabled_at = db.execute("SELECT enabled_at FROM gate_paper_run WHERE id=1").fetchone()[0]

    def sweep(self, db, now, *, reason="settlement"):
        rows = db.execute(ENTRIES).fetchall()
        wallet = account(rows, now, db.execute(TRANSFERS, (now,)))
        excess = min(wallet["cash"], wallet["cash"] + wallet["reserved"] - WALLET_CAP)
        if excess > 0:
            db.execute("INSERT INTO gate_paper_wallet_transfers(at,amount,reason) VALUES (?,?,?)",
                       (int(now), stored(excess), reason))

    def activate_wallets(self, now=None):
        now = time.time() if now is None else now
        with closing(self.history.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.sweep(db, now, reason="opening")

    @staticmethod
    def progress(db, quote, reason):
        db.execute("""INSERT INTO gate_paper_progress VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET start=excluded.start, at=excluded.at, reason=excluded.reason
                    WHERE excluded.at >= gate_paper_progress.at""", (quote.start, quote.at, reason))
        return False

    def record(self, db, event_id, quote, preview_json):
        if (quote.at < self.enabled_at or quote.stage != MIDDLE
                or db.execute("SELECT 1 FROM gate_paper_entries WHERE start=?", (quote.start,)).fetchone()):
            return False
        snapshot = db.execute("SELECT payload FROM report WHERE id=1").fetchone()
        if not snapshot:
            return self.progress(db, quote, "等待模型验证结果")
        report = json.loads(snapshot["payload"])
        stage = report["stages"].get(MIDDLE.key, {})
        if report["version"] != MODEL_VERSION or not stage.get("ready") or stage["validation_end"] >= quote.at:
            return self.progress(db, quote, "等待有效模型和新一轮报价")
        prior_row = db.execute("""SELECT twap FROM quotes WHERE start = ? AND at >= ? AND at < ?
                                  ORDER BY at LIMIT 1""", (quote.start, quote.at - TWAP_WINDOW, quote.at)).fetchone()
        prior = replace(quote, twap=Decimal(prior_row["twap"])) if prior_row else None
        up = model_probability(stage.get("model_kind", "original"), stage["weights"], quote.features(prior))
        if up == 0.5:
            return self.progress(db, quote, "涨跌概率持平")
        side = "up" if up > 0.5 else "down"
        wallet = account(db.execute(ENTRIES).fetchall(), quote.at, db.execute(TRANSFERS, (quote.at,)))
        cash = wallet["cash"]
        if cash < MIN_ENTRY_USDT and wallet["pending"]:
            return self.progress(db, quote, "可用余额不足，等待已有仓位结算")
        topup = BUDGET - cash if cash < MIN_ENTRY_USDT else Decimal(0)
        confidence = max(up, 1 - up)
        order, reason = paper_order(preview_json, side, confidence, cash + topup, congestion_reader(db)(quote))
        if order is None:
            direction = "看涨" if side == "up" else "看跌"
            return self.progress(db, quote, f"{direction} · {reason}")
        cost, payout = order
        inserted = db.execute("INSERT OR IGNORE INTO gate_paper_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                              (quote.start, event_id, quote.at, side, stored(cost), stored(topup),
                               payout, confidence)).rowcount
        if inserted:
            self.progress(db, quote, "本轮已记单")
        return bool(inserted)

    def state(self, now=None):
        now = time.time() if now is None else now
        with closing(self.history.connect()) as db:
            db.execute("BEGIN")
            rows = db.execute(ENTRIES).fetchall()
            wallet = account(rows, now, db.execute(TRANSFERS, (now,)))
            progress = db.execute("SELECT start, at, reason FROM gate_paper_progress WHERE id=1").fetchone()
        current = int(now) // PERIOD * PERIOD
        elapsed = now - current
        if any(row["start"] == current for row in rows):
            status = "本轮已记单，等待 Gate 官方结算"
        elif elapsed < MIDDLE.first:
            status = "开盘首分钟，等待盘中入场窗口"
        elif elapsed >= MIDDLE.last + 1:
            status = "本轮盘中入场窗口已结束"
        elif progress is not None and progress["start"] == current:
            status = progress["reason"] if now - progress["at"] <= 15 else "等待新的盘中兑付预览"
        else:
            status = "等待本轮首份盘中兑付预览"
        first = self.enabled_at // PERIOD * PERIOD
        if self.enabled_at - first > MIDDLE.last:
            first += PERIOD
        completed = max(0, (int(now) // PERIOD * PERIOD - first) // PERIOD)
        entered = sum(row["start"] + PERIOD <= now for row in rows)
        return {"stake": STAKE, "min_stake": int(BASE_STAKE), "max_stake": int(RAISED_STAKE),
                "enabled_at": self.enabled_at, "entries": len(rows),
                "pending": wallet["pending"], "missed": max(0, completed - entered),
                "cash": float(wallet["cash"]), "equity": float(wallet["cash"] + wallet["reserved"]),
                "wallet_cap": int(WALLET_CAP), "funds": float(wallet["funds"]),
                "total_equity": float(wallet["cash"] + wallet["reserved"] + wallet["funds"]),
                "transfers": wallet["recent_transfers"],
                "checked_at": int(now), "entry_status": status, "last_check": dict(progress) if progress else None,
                "topups": float(wallet["topups"]), "topup_count": wallet["topup_count"],
                "stats": wallet["stats"], "recent": wallet["recent"]}
