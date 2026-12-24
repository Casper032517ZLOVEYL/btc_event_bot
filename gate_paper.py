"""Record Gate paper entries and segregate settled cash above the wallet cap."""

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from threading import Event

from .gate_congestion import congestion_reader, skip_congested
from .gate_entry import VERSION as STAGE_POLICY
from .gate_model import fit_model, model_probability
from .gate_price_calibration import VERSION as CALIBRATED_POLICY
from .gate_regime import entry_trend
from .gate_stake import BUDGET, reprice_preview
from .gate_twap import MODEL_STAGES, PERIOD, QUOTE_ROWS, TWAP_WINDOW, stage_examples, stage_samples, stored
from .gate_walk_forward import display_stats, profit_stats
from .signals import MIN_ENTRY_USDT, MIN_SAMPLES

MIDDLE = MODEL_STAGES[1]
ENTRY_POLICY = "direction-book-v1"
DUAL_POLICY = "book-path-double-confirm-v1"
BASE_STAKE = Decimal(MIN_ENTRY_USDT)
BASE_EDGE = Decimal("0.01")
WALLET_CAP = Decimal(25)
INITIAL_CAPITAL = 25
RAISED_STAKE = Decimal(7)
RAISE_CONFIDENCE = Decimal("0.65")
RAISE_EDGE = Decimal("0.05")
HEDGE_CONFIDENCE = 0.55
TRAIN_CHECKPOINTS = 720
TRAIN_INTERVAL = 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_paper_run (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled_at INTEGER NOT NULL,
    initial_capital INTEGER NOT NULL CHECK (initial_capital > 0)
);
CREATE TABLE IF NOT EXISTS gate_paper_policy_changes (
    id INTEGER PRIMARY KEY, changed_at INTEGER NOT NULL, previous TEXT NOT NULL, policy TEXT NOT NULL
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
    reason TEXT NOT NULL CHECK (reason IN ('opening', 'settlement', 'profit_topup'))
);
CREATE TABLE IF NOT EXISTS gate_paper_progress (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    start INTEGER NOT NULL,
    at INTEGER NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gate_paper_hedges (
    start INTEGER PRIMARY KEY REFERENCES gate_paper_entries(start) ON DELETE CASCADE,
    at INTEGER NOT NULL,
    cost TEXT NOT NULL,
    payout TEXT NOT NULL,
    probability REAL NOT NULL,
    triggered_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gate_paper_pause (
    id INTEGER PRIMARY KEY CHECK(id=1), paused_at INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS gate_paper_pause_entries BEFORE INSERT ON gate_paper_entries
WHEN EXISTS(SELECT 1 FROM gate_paper_pause WHERE id=1) BEGIN SELECT RAISE(IGNORE); END;
CREATE TRIGGER IF NOT EXISTS gate_paper_pause_hedges BEFORE INSERT ON gate_paper_hedges
WHEN EXISTS(SELECT 1 FROM gate_paper_pause WHERE id=1) BEGIN SELECT RAISE(IGNORE); END;
"""
ENTRIES = """
SELECT e.*, r.official_outcome, r.settled_at,
       h.at AS hedge_at, h.cost AS hedge_cost, h.payout AS hedge_payout,
       h.probability AS hedge_probability, h.triggered_at_ms AS hedge_triggered_at_ms
FROM gate_paper_entries e JOIN gate_public_rounds r USING (event_id, start)
LEFT JOIN gate_paper_hedges h ON h.start=e.start
ORDER BY e.start DESC
"""
TRANSFERS = "SELECT id, at, amount, reason FROM gate_paper_wallet_transfers WHERE at<=? ORDER BY id DESC"


def train_entry_model(db, as_of):
    rows = db.execute(QUOTE_ROWS + """
        JOIN gate_public_rounds public ON public.start=rounds.start AND public.target=rounds.target
        WHERE quotes.source='gate-preview' AND public.official_outcome IN ('Up','Down')
          AND rounds.official_outcome=lower(public.official_outcome)
          AND public.settled_at>=public.start+? AND public.settled_at<?
          AND rounds.settled_at=public.settled_at
        ORDER BY quotes.start, quotes.at
        """, (PERIOD, as_of))
    samples = stage_samples(rows, middle_interval=TRAIN_INTERVAL)[MIDDLE.key]
    training = sorted(samples, key=lambda row: row.settled_at)[-TRAIN_CHECKPOINTS:]
    if (len({row.quote.start for row in training}) < MIN_SAMPLES or len({row.actual for row in training}) < 2):
        return None
    weights = fit_model("market_twap", stage_examples(training))
    return training[-1].settled_at, tuple(weights)


def check_opening_book(payload):
    # Two independently fetched asks may straddle a price move. Normalizing
    # such a pair can manufacture an edge even when the model adds nothing.
    try:
        sides = json.loads(payload)["sides"]
        asks = [Decimal(str(sides[key]["asks"][0][0])) for key in ("up", "down")]
        if not all(price.is_finite() and 0 < price < 1 for price in asks):
            return "双边卖一价无效，等待下一份盘口"
    except (KeyError, IndexError, TypeError, ValueError, ArithmeticError):
        return "双边卖一价缺失，等待下一份盘口"
    if sum(asks) < 1:
        return "双边卖一价之和低于 1，等待下一份盘口"
    return None


def paper_order(preview, side, confidence, cash, congestion):
    probability = Decimal(str(confidence))
    if probability <= Decimal("0.5"):
        return None, f"估计胜率 {probability:.1%}，仅考虑超过 50% 的方向并检查含费保本胜率"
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
    breakeven = BASE_STAKE / Decimal(payout)
    if probability <= breakeven + BASE_EDGE:
        return None, (f"估计胜率 {probability:.1%}，含费保本胜率 {breakeven:.1%}，"
                      f"优势须超过 {BASE_EDGE * 100:.0f} 个百分点")
    return (BASE_STAKE, payout), None


def opposite(side):
    return "down" if side == "up" else "up"


def account(rows, now, transfers, initial_capital):
    cash = Decimal(initial_capital)
    reserved = topups = Decimal(0)
    closed, funding, recent = [], [], []
    topup_count = 0
    for row in rows:
        cost, deposit = Decimal(row["cost"]), Decimal(row["topup"])
        hedge = None
        if row["hedge_at"] is not None and row["hedge_at"] <= now:
            hedge = {"at": row["hedge_at"], "side": opposite(row["side"]), "cost": row["hedge_cost"],
                     "payout": row["hedge_payout"], "triggered_at_ms": row["hedge_triggered_at_ms"],
                     "entry_probability": row["hedge_probability"], "net": None}
            cost += Decimal(hedge["cost"])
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
            if hedge:
                hedge_returned = Decimal(hedge["payout"]) if not hit else Decimal(0)
                hedge["net"] = float(hedge_returned - Decimal(hedge["cost"]))
                returned += hedge_returned
            cash += returned
            pnl = returned - cost
            closed.append((settled_at, hit, pnl))
            funding.append((settled_at, 1, pnl))
        else:
            reserved += cost
        if len(recent) < 12:
            recent.append({**dict(row), "hit": hit, "net": float(pnl) if pnl is not None else None, "hedge": hedge})

    funds = Decimal(0)
    recent_transfers = []
    for row in transfers:
        amount = Decimal(row["amount"])
        funds += amount
        if len(recent_transfers) < 12:
            recent_transfers.append({**dict(row), "amount": float(amount)})
    cash -= funds

    # Internal transfers move cash between wallets without changing total equity.
    equity, mark, peak, drawdown = Decimal(initial_capital), Decimal(1), Decimal(1), Decimal(0)
    for _, kind, change in sorted(funding):
        if kind == 1 and equity > 0:
            mark *= (equity + change) / equity
            peak = max(peak, mark)
            drawdown = max(drawdown, (peak - mark) / peak)
        equity += change
    stats = display_stats(profit_stats(sorted(closed, key=lambda trade: trade[0]), stake=initial_capital))
    stats["drawdown_rate"] = float(drawdown)
    return {"cash": cash, "reserved": reserved, "topups": topups, "topup_count": topup_count,
            "funds": funds, "recent_transfers": recent_transfers,
            "stats": stats, "recent": recent, "pending": len(rows) - len(closed)}


class GatePaper:
    def __init__(self, history, now=None, *, shadow=None):
        self.shadow = shadow
        self.history = history
        self._model = None
        self._refresh_requested = Event()
        self.request_refresh()
        with closing(history.connect()) as db, db:
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            columns = {column[1] for column in db.execute("PRAGMA table_info(gate_paper_entries)")}
            if "entry_probability" not in columns:
                db.execute("ALTER TABLE gate_paper_entries ADD COLUMN entry_probability REAL")
            if "triggered_at_ms" not in columns:
                db.execute("ALTER TABLE gate_paper_entries ADD COLUMN triggered_at_ms INTEGER")
            if "entry_policy" not in columns:
                db.execute("ALTER TABLE gate_paper_entries ADD COLUMN entry_policy TEXT")
            transfer_schema = db.execute("SELECT sql FROM sqlite_master WHERE name='gate_paper_wallet_transfers'").fetchone()[0]
            if "'profit_topup'" not in transfer_schema:
                db.execute("ALTER TABLE gate_paper_wallet_transfers RENAME TO gate_paper_wallet_transfers_legacy")
                db.execute("""CREATE TABLE gate_paper_wallet_transfers (
                    id INTEGER PRIMARY KEY, at INTEGER NOT NULL, amount TEXT NOT NULL,
                    reason TEXT NOT NULL CHECK (reason IN ('opening', 'settlement', 'profit_topup')))""")
                db.execute("""INSERT INTO gate_paper_wallet_transfers (id,at,amount,reason)
                    SELECT id,at,amount,reason FROM gate_paper_wallet_transfers_legacy""")
                db.execute("DROP TABLE gate_paper_wallet_transfers_legacy")
            columns = {column[1] for column in db.execute("PRAGMA table_info(gate_paper_run)")}
            if "initial_capital" not in columns:
                # Older ledgers started with 10 USDT.
                db.execute("ALTER TABLE gate_paper_run ADD COLUMN initial_capital INTEGER NOT NULL DEFAULT 10 CHECK (initial_capital > 0)")
            if "entry_policy" not in columns:
                db.execute(f"ALTER TABLE gate_paper_run ADD COLUMN entry_policy TEXT NOT NULL DEFAULT '{ENTRY_POLICY}'")
            db.execute("INSERT OR IGNORE INTO gate_paper_run(id,enabled_at,initial_capital) VALUES (1, ?, ?)",
                       (int(time.time() if now is None else now), INITIAL_CAPITAL))

    def pause(self, now=None):
        at = int(time.time() if now is None else now)
        with closing(self.history.connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO gate_paper_pause VALUES(1,?)", (at,))

    @staticmethod
    def paused_at(db):
        row = db.execute("SELECT paused_at FROM gate_paper_pause WHERE id=1").fetchone()
        return row[0] if row else None

    def use_calibrated_policy(self, now=None):
        """Change only the simulation policy. Preserve balances, positions and run start."""
        at = int(time.time() if now is None else now)
        with closing(self.history.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self.paused_at(db) is not None:
                return
            previous = self.run_settings(db)["entry_policy"]
            if previous in (CALIBRATED_POLICY, STAGE_POLICY):
                return
            db.execute("INSERT INTO gate_paper_policy_changes(changed_at,previous,policy) VALUES(?,?,?)",
                       (at, previous, CALIBRATED_POLICY))
            db.execute("UPDATE gate_paper_run SET entry_policy=? WHERE id=1", (CALIBRATED_POLICY,))

    @staticmethod
    def policy_since(db, enabled_at):
        latest = db.execute("SELECT changed_at FROM gate_paper_policy_changes ORDER BY id DESC LIMIT 1").fetchone()
        return max(enabled_at, latest[0]) if latest else enabled_at

    def request_refresh(self):
        self._refresh_requested.set()

    def run(self, stop):
        while not stop.is_set():
            if not self._refresh_requested.wait(timeout=1) or stop.is_set():
                continue
            self._refresh_requested.clear()
            try:
                with closing(self.history.connect()) as db:
                    db.execute("BEGIN")
                    paused = self.paused_at(db) is not None
                    before = time.time()
                    self._model = train_entry_model(db, before)
                    if self.shadow is not None:
                        try:
                            self.shadow.refresh(db, before)
                        except (sqlite3.Error, ValueError, ArithmeticError, KeyError, TypeError) as exc:
                            self.shadow.model = None
                            print(f"Gate 对照模型暂停（{exc}）", flush=True)
                if self.shadow is not None and not paused:
                    try:
                        from .gate_entry_forward import process
                        process(self.history, time.time())
                    except (sqlite3.Error, ValueError, KeyError, IndexError, ArithmeticError, TypeError) as exc:
                        print(f"Gate 分时校准验证暂停（{exc}）", flush=True)
            except (sqlite3.Error, ValueError) as exc:
                print(f"Gate 模拟入场训练稍后重试（{exc}）", flush=True)
                if not stop.wait(5):
                    self.request_refresh()

    @staticmethod
    def run_settings(db):
        return db.execute("SELECT enabled_at,initial_capital,entry_policy FROM gate_paper_run WHERE id=1").fetchone()

    def sweep(self, db, now, *, reason="settlement"):
        if self.paused_at(db) is not None:
            return
        rows = db.execute(ENTRIES).fetchall()
        wallet = account(rows, now, db.execute(TRANSFERS, (now,)), self.run_settings(db)["initial_capital"])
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

    @staticmethod
    def fund_from_profit(db, at, amount):
        if amount > 0:
            db.execute("""INSERT INTO gate_paper_wallet_transfers (at,amount,reason)
                VALUES (?,?,'profit_topup')""", (at, stored(-amount)))

    def hedge(self, db, position, quote, preview, estimated_up, cash, profit):
        if position["hedge_at"] is not None or quote.at <= position["at"]:
            return False
        side = opposite(position["side"])
        confidence = estimated_up if side == "up" else 1 - estimated_up
        crossed = quote.twap > quote.target if side == "up" else quote.twap < quote.target
        if confidence < HEDGE_CONFIDENCE or not crossed:
            return self.progress(db, quote, "本轮已开仓，等待盘中反向确认")
        # Require an observed crossing since entry, including the opening quote.
        previous = db.execute("""SELECT twap FROM gate_public_quotes
            WHERE event_id=? AND at>=? AND at<?""", (position["event_id"], position["at"], quote.at))
        was_on_primary_side = any((Decimal(price) <= quote.target if side == "up"
                                   else Decimal(price) >= quote.target) for (price,) in previous)
        if not was_on_primary_side:
            return self.progress(db, quote, "本轮已开仓，尚未观察到 TWAP 穿越目标价")
        subsidy = max(Decimal(0), BASE_STAKE - cash)
        if profit < subsidy:
            return self.progress(db, quote, "对冲跳过，可用余额和已结算利润合计不足 5 USDT")
        payouts = reprice_preview(preview, BASE_STAKE)
        if not payouts or not payouts[side][1]:
            return self.progress(db, quote, "对冲跳过，反向盘口深度或最小数量不足")
        payout = payouts[side][0]
        combined_cost = Decimal(position["cost"]) + BASE_STAKE
        worst_net = min(Decimal(position["payout"]), Decimal(payout)) - combined_cost
        if worst_net < 0:
            return self.progress(db, quote, f"对冲跳过，双边含费保本未达标，最差净盈亏 {worst_net:.2f} USDT")
        inserted = db.execute("""INSERT OR IGNORE INTO gate_paper_hedges
            (start,at,cost,payout,probability,triggered_at_ms) VALUES (?,?,?,?,?,?)""",
                              (quote.start, quote.at, stored(BASE_STAKE), payout, confidence,
                               time.time_ns() // 1_000_000)).rowcount
        if inserted:
            self.fund_from_profit(db, quote.at, subsidy)
            self.progress(db, quote, f"本轮已对冲，双边最差净盈亏 {worst_net:.2f} USDT")
        return bool(inserted)

    def forecast(self, db, quote):
        model = self._model
        if model is None or model[0] >= quote.at:
            return None
        prior_row = db.execute("""SELECT twap FROM quotes WHERE start = ? AND at >= ? AND at < ? AND source='gate-preview'
                                  ORDER BY at LIMIT 1""", (quote.start, quote.at - TWAP_WINDOW, quote.at)).fetchone()
        prior = replace(quote, twap=Decimal(prior_row["twap"])) if prior_row else None
        model_up = model_probability("market_twap", model[1], quote.features(prior))
        return model_up, (quote.market_up + model_up) / 2

    def observe(self, db, event_id, quote, preview_json):
        if quote.stage != MIDDLE:
            return None
        forecast = self.forecast(db, quote)
        if forecast is None:
            return None
        _, estimated_up = forecast
        if self.shadow is not None:
            try:
                self.shadow.record(db, event_id, quote, preview_json, estimated_up)
            except (sqlite3.Error, ValueError, ArithmeticError, KeyError, TypeError) as exc:
                print(f"Gate 对照记录跳过（{exc}）", flush=True)
        return forecast

    def record(self, db, event_id, quote, preview_json):
        if quote.stage != MIDDLE or self.paused_at(db) is not None:
            return False
        enabled_at, initial_capital, policy = self.run_settings(db)
        if policy in (CALIBRATED_POLICY, STAGE_POLICY):
            enabled_at = self.policy_since(db, enabled_at)
            if policy == STAGE_POLICY:
                # Do not enter a partial round or inherit the old policy's trigger.
                enabled_at = (enabled_at+PERIOD-1)//PERIOD*PERIOD
        if quote.at < enabled_at:
            return False
        rows = db.execute(ENTRIES).fetchall()
        position = next((row for row in rows if row["start"] == quote.start), None)
        if position is not None and (position["event_id"] != event_id or position["hedge_at"] is not None):
            return False
        forecast = self.observe(db, event_id, quote, preview_json)
        if forecast is None:
            return self.progress(db, quote, "等待盘中模型或更新的 Gate 报价")
        model_up, estimated_up = forecast
        wallet = account(rows, quote.at, db.execute(TRANSFERS, (quote.at,)), initial_capital)
        cash = wallet["cash"]
        if position is not None:
            if policy in (DUAL_POLICY, CALIBRATED_POLICY, STAGE_POLICY):
                return self.progress(db, quote, "本轮已开仓，等待 Gate 官方结算")
            return self.hedge(db, position, quote, preview_json, estimated_up, cash, wallet["funds"])
        if policy not in (DUAL_POLICY, CALIBRATED_POLICY, STAGE_POLICY):
            invalid_book = check_opening_book(preview_json)
            if invalid_book:
                return self.progress(db, quote, invalid_book)
        subsidy = min(wallet["funds"], max(Decimal(0), BASE_STAKE - cash))
        cash += subsidy
        if cash < BASE_STAKE and wallet["pending"]:
            return self.progress(db, quote, "可用余额和已结算利润不足，等待已有仓位结算")
        topup = BUDGET - cash if cash < BASE_STAKE else Decimal(0)
        if policy in (CALIBRATED_POLICY, STAGE_POLICY):
            if self.shadow is None or self.shadow.calibration is None or self.shadow.price_model is None:
                return self.progress(db, quote, "等待价格模型与校准样本就绪")
            if policy == STAGE_POLICY:
                if self.shadow.stage_calibration is None:
                    return self.progress(db,quote,"等待分时校准训练完成")
                confirmed, status = self.shadow.stage_confirmation(db, event_id, quote, enabled_at)
            else:
                confirmed, status = self.shadow.calibrated_confirmation(db, event_id, quote, enabled_at)
            if confirmed is None:
                return self.progress(db, quote, status)
            side, raw, confidence, payout = confirmed
            return self.save_entry(db, event_id, quote, policy, side, raw, confidence,
                                   BASE_STAKE, payout, topup, subsidy)
        if policy == DUAL_POLICY:
            if self.shadow is None or self.shadow.model is None:
                return self.progress(db, quote, "等待双模型训练和新盘口")
            confirmed, status = self.shadow.paper_confirmation(db, event_id, quote, enabled_at)
            if confirmed is None:
                return self.progress(db, quote, status)
            side, confidence, payout = confirmed
            return self.save_entry(db, event_id, quote, policy, side, confidence, confidence,
                                   BASE_STAKE, payout, topup, subsidy)
        if policy != ENTRY_POLICY:
            return self.progress(db, quote, "未知模拟策略，暂停记单")
        congestion = congestion_reader(db)(quote)
        if skip_congested(congestion, estimated_up):
            return self.progress(db, quote, "TWAP 贴近目标且波幅小，方向置信度不足，等待新报价")
        trend = entry_trend(db, quote, event_id)
        if estimated_up == .5:
            return self.progress(db, quote, "涨跌各 50%，等待方向明确")
        side, confidence, raw_probability = (
            ("up", estimated_up, model_up) if estimated_up > .5
            else ("down", 1 - estimated_up, 1 - model_up))
        direction = "看涨" if side == "up" else "看跌"
        if trend and side != trend:
            move = "上行" if trend == "up" else "下行"
            return self.progress(db, quote, f"{direction} 跳过，Gate TWAP 明显{move}并位于目标价同侧")
        order, reason = paper_order(preview_json, side, confidence, cash + topup, congestion)
        if order is None:
            return self.progress(db, quote, f"{direction} {reason}")
        cost, payout = order
        return self.save_entry(db, event_id, quote, policy, side, raw_probability, confidence,
                               cost, payout, topup, subsidy)

    def save_entry(self, db, event_id, quote, policy, side, raw_probability, confidence, cost, payout, topup, subsidy):
        triggered_at_ms = time.time_ns() // 1_000_000
        inserted = db.execute("""INSERT OR IGNORE INTO gate_paper_entries
            (start,event_id,at,side,cost,topup,payout,probability,entry_probability,triggered_at_ms,entry_policy)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                              (quote.start, event_id, quote.at, side, stored(cost), stored(topup),
                               payout, raw_probability, confidence, triggered_at_ms, policy)).rowcount
        if inserted:
            self.fund_from_profit(db, quote.at, subsidy)
            self.progress(db, quote, "本轮已记单")
        return bool(inserted)

    def state(self, now=None):
        now = time.time() if now is None else now
        with closing(self.history.connect()) as db:
            db.execute("BEGIN")
            paused_at = self.paused_at(db)
            if paused_at is not None:
                now = min(now, paused_at)
            enabled_at, initial_capital, policy = self.run_settings(db)
            rows = db.execute(ENTRIES).fetchall()
            wallet = account(rows, now, db.execute(TRANSFERS, (now,)), initial_capital)
            since = self.policy_since(db, enabled_at)
            # Missing market data must not look like deliberate abstentions.
            observed = db.execute("""SELECT count(*) FROM gate_public_rounds g
                WHERE g.start>=? AND g.start+?<=? AND (
                  EXISTS (SELECT 1 FROM gate_public_previews p WHERE p.event_id=g.event_id
                    AND p.at>=? AND p.at BETWEEN g.start+? AND g.start+?)
                  OR EXISTS (SELECT 1 FROM gate_paper_entries e WHERE e.start=g.start))""",
                (enabled_at-MIDDLE.last, PERIOD, now, enabled_at, MIDDLE.first, MIDDLE.last)).fetchone()[0]
            progress = db.execute("SELECT start, at, reason FROM gate_paper_progress WHERE id=1 AND at>=?", (since,)).fetchone()
        current = int(now) // PERIOD * PERIOD
        elapsed = now - current
        position = next((row for row in rows if row["start"] == current), None)
        if position is not None and position["hedge_at"] is not None:
            status = progress["reason"] if progress and progress["start"] == current else "本轮已对冲，等待 Gate 官方结算"
        elif position is not None and elapsed <= MIDDLE.last and progress and progress["start"] == current:
            status = progress["reason"]
        elif position is not None:
            status = "本轮已记单，等待 Gate 官方结算"
        elif elapsed < MIDDLE.first:
            status = "开盘首分钟，等待盘中入场窗口"
        elif elapsed >= MIDDLE.last + 1:
            status = "本轮盘中入场窗口已结束"
        elif progress is not None and progress["start"] == current:
            status = progress["reason"] if now - progress["at"] <= 15 else "等待新的盘中兑付预览"
        else:
            status = "等待本轮首份盘中兑付预览"
        if policy == DUAL_POLICY and not status.startswith("双模型"):
            status = "双模型 · " + status
        if policy == CALIBRATED_POLICY:
            status = "TWAP 校准版 · " + status
        if policy == STAGE_POLICY:
            status = "TWAP 分时校准 · " + status
        first = enabled_at // PERIOD * PERIOD
        if enabled_at - first > MIDDLE.last:
            first += PERIOD
        completed = max(0, (int(now) // PERIOD * PERIOD - first) // PERIOD)
        entered = sum(row["start"] + PERIOD <= now for row in rows)
        if paused_at is not None:
            status, progress = "模拟已停止 · 仅保留历史账本", None
        return {"paused_at": paused_at, "stake": initial_capital, "min_stake": int(BASE_STAKE),
                "max_stake": None if policy in (DUAL_POLICY, CALIBRATED_POLICY, STAGE_POLICY) else int(RAISED_STAKE),
                "policy_since": since,
                "enabled_at": enabled_at, "entries": len(rows), "entry_policy": policy,
                "hedges": sum(row["hedge_at"] is not None for row in rows),
                "pending": wallet["pending"], "missed": max(0, observed - entered),
                "missing_previews": max(0, completed - observed),
                "policy_entries": sum(r["at"] >= since and r["entry_policy"] == policy for r in rows),
                "cash": float(wallet["cash"]), "equity": float(wallet["cash"] + wallet["reserved"]),
                "wallet_cap": int(WALLET_CAP), "funds": float(wallet["funds"]),
                "total_equity": float(wallet["cash"] + wallet["reserved"] + wallet["funds"]),
                "transfers": wallet["recent_transfers"],
                "checked_at": int(now), "entry_status": status, "last_check": dict(progress) if progress else None,
                "topups": float(wallet["topups"]), "topup_count": wallet["topup_count"],
                "stats": wallet["stats"], "recent": wallet["recent"]}
