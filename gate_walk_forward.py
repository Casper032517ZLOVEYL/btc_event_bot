"""Time-ordered Gate mid-round P&L research using official outcomes and 5 USDT previews."""

import sqlite3
import time
from bisect import bisect_left
from contextlib import closing
from decimal import Decimal
from functools import lru_cache
from itertools import groupby
from threading import Condition, Event

from .gate_congestion import congestion_reader
from .gate_model import model_probability
from .gate_stake import STAKE, stake_rows
from .gate_twap import MODEL_STAGES, calibrate_entry_model, filter_entry_scores, quoted_returns, stage_samples
from .signals import MIN_ENTRY_USDT, MIN_SAMPLES

WINDOW = 6 * 3600
TRAINING_WINDOWS = 2
MIN_WINDOWS = 3
RECENT_WINDOWS = 12
REFRESH = 5
MIDDLE = MODEL_STAGES[1]
CHECKPOINT_SECONDS = 30

# Opening previews can supply lagged features for the first mid-round preview.
# A manually entered settlement is never promoted to an official result.
PREVIEW_ROWS = """
SELECT q.*, r.target, NULL AS settlement, r.settled_at, r.official_outcome
FROM quotes q JOIN rounds r USING (start)
WHERE q.source = 'gate-preview' AND q.cost = ? AND q.at - q.start BETWEEN 0 AND ?
ORDER BY q.start, q.at
"""


def profit_stats(trades, *, stake=None):
    balance = peak = drawdown = Decimal(0)
    profit = loss = drawdown_rate = Decimal(0)
    hits = 0
    for _, hit, pnl in trades:
        hits += hit
        balance += pnl
        peak = max(peak, balance)
        drawdown = max(drawdown, peak - balance)
        if stake is not None:
            profit += max(pnl, Decimal(0))
            loss += max(-pnl, Decimal(0))
            drawdown_rate = max(drawdown_rate, (peak - balance) / (Decimal(stake) + peak))
    result = {"trades": len(trades), "hits": hits, "net": balance, "drawdown": drawdown}
    if stake is not None:
        result.update(profit=profit, loss=loss, drawdown_rate=drawdown_rate)
    return result


def display_stats(stats):
    return {key: float(value) if isinstance(value, Decimal) else value for key, value in stats.items()}


def score_model(kind, weights, samples):
    scores = [(row.quote, model_probability(kind, weights, row.features), row.actual) for row in samples]
    return filter_entry_scores(samples, scores)


def simulate(scores, rules):
    return sorted(trade for side, (cutoff, cap) in rules.items()
                  for trade in quoted_returns(scores, side, cutoff, cap))


def simulate_checkpoints(kind, weights, rules, rounds, checkpoints):
    first_entries = []
    for sample in rounds:
        quotes = checkpoints[sample.quote.start]
        trades = simulate(score_model(kind, weights, quotes), rules)
        if trades:
            first_entries.append(trades[0])
    return first_entries


def confirm_before(samples, boundary):
    return tuple(row for row in samples if row.actual is not None and row.settled_at is not None
                 and row.settled_at < boundary)


def sample_window(samples, starts, start, end, now):
    def between(left, right):
        return samples[bisect_left(starts, left):bisect_left(starts, right)]

    calibration_start = start - WINDOW
    training = confirm_before(between(calibration_start - TRAINING_WINDOWS * WINDOW, calibration_start),
                              calibration_start)
    calibration = confirm_before(between(calibration_start, start), start)
    quoted = between(start, end)
    test = confirm_before(quoted, now)
    return training, calibration, quoted, test


def can_calibrate(training, calibration):
    return (min(len(training), len(calibration)) >= MIN_SAMPLES
            and len({row.actual for row in training}) == 2)


@lru_cache(maxsize=64)
def calibrate(training, calibration):
    selected, original = calibrate_entry_model(training, calibration)
    rules = {side: rule[:2] for side, rule in selected.rules.items()}
    original_rules = {side: rule[:2] for side, rule in original.rules.items()}
    return (selected.kind, selected.weights, rules, original.weights, original_rules,
            profit_stats(simulate(selected.scores, rules)))


def efficiency(in_sample, out_sample, stake=MIN_ENTRY_USDT):
    if len(out_sample) < MIN_WINDOWS:
        return None, f"至少需要 {MIN_WINDOWS} 个完成且可评估的样本外窗口"
    if min(sum(window["trades"] for window in group) for group in (in_sample, out_sample)) < MIN_SAMPLES:
        return None, f"校准和样本外均需至少 {MIN_SAMPLES} 笔模拟入场"
    calibration_net = sum(window["net"] for window in in_sample)
    if calibration_net - max(window["net"] for window in in_sample) < stake:
        return None, "扣除最赚钱的校准窗口后，校准净收益不足一笔入场成本"
    # Both sums cover the same number of six-hour intervals with the same fixed stake.
    test_net = sum(window["net"] for window in out_sample)
    return round(float(test_net / calibration_net), 6), None


def replay_windows(samples, now, *, checkpoints=None, stake=MIN_ENTRY_USDT):
    risk_stake = stake if stake != MIN_ENTRY_USDT else None
    starts = [row.quote.start for row in samples]
    confirmed = confirm_before(samples, now)
    summary = {"paired": len(confirmed), "windows": 0, "profitable_windows": 0, "wfe": None,
               "wfe_reason": f"至少需要 {MIN_WINDOWS} 个完成且可评估的样本外窗口",
               "train_hours": TRAINING_WINDOWS * WINDOW // 3600, "window_hours": WINDOW // 3600,
               "min_rounds": MIN_SAMPLES, "stake": stake, "recent": [],
               "latest_settlement_at": max((row.settled_at for row in confirmed), default=None),
               "active": None, "result": None}
    if checkpoints is not None:
        summary.update(checkpoint_seconds=CHECKPOINT_SECONDS,
                       rounds_with_rechecks=sum(len(checkpoints[row.quote.start]) > 1 for row in confirmed))
    if not starts:
        return summary

    test_start = starts[0] + (TRAINING_WINDOWS + 1) * WINDOW
    reports = []
    outside_trades = []
    original_trades = []
    recheck_trades = []
    in_sample = []
    out_sample = []
    for start in range(test_start, max(test_start, int(now)) + 1, WINDOW):
        end = start + WINDOW
        training, calibration, quoted, test = sample_window(samples, starts, start, end, now)
        window = {"start": start, "end": end, "training": len(training), "calibration": len(calibration),
                  "paired": len(test), "quoted": len(quoted)}
        can_fit = can_calibrate(training, calibration)
        if now < end:
            if now < start:
                window["status"] = "等待测试窗开始"
            elif not can_fit:
                window["status"] = "训练或校准数据不足"
            elif not test:
                window["status"] = "等待首轮 Gate 官方结算"
            else:
                kind, weights, rules, _, _, _ = calibrate(training, calibration)
                trades = simulate(score_model(kind, weights, test), rules)
                window.update(status=None if trades else "已结算轮次暂无符合门槛的模拟入场",
                              provisional=display_stats(profit_stats(trades)))
                if checkpoints is not None:
                    rechecks = simulate_checkpoints(kind, weights, rules, test, checkpoints)
                    window["rechecks"] = display_stats(profit_stats(rechecks, stake=risk_stake))
            summary["active"] = window
            break
        if not can_fit:
            window["status"] = "训练或校准数据不足"
        elif len(test) < len(quoted):
            window["status"] = "等待 Gate 官方结算"
        elif len(test) < MIN_SAMPLES:
            window["status"] = "样本外配对不足"
        else:
            kind, weights, rules, original, original_rules, inside = calibrate(training, calibration)
            trades = simulate(score_model(kind, weights, test), rules)
            baseline_trades = simulate(score_model("original", original, test), original_rules)
            outside = profit_stats(trades)
            outside_trades.extend(trades)
            original_trades.extend(baseline_trades)
            in_sample.append(inside)
            out_sample.append(outside)
            window.update(status="已验证" if trades else "无符合条件的模拟入场", model=kind,
                          inside=display_stats(inside), outside=display_stats(outside),
                          original=display_stats(profit_stats(baseline_trades)))
            if checkpoints is not None:
                rechecks = simulate_checkpoints(kind, weights, rules, test, checkpoints)
                recheck_trades.extend(rechecks)
                window["rechecks"] = display_stats(profit_stats(rechecks, stake=risk_stake))
        reports.append(window)

    summary["windows"] = len(out_sample)
    summary["recent"] = reports[-RECENT_WINDOWS:][::-1]
    summary["wfe"], summary["wfe_reason"] = efficiency(in_sample, out_sample, stake)
    if out_sample:
        outside = profit_stats(outside_trades)
        without_best = float(outside["net"] - max(window["net"] for window in out_sample)) if len(out_sample) >= 2 else None
        summary["profitable_windows"] = sum(window["net"] > 0 for window in out_sample)
        summary["result"] = {**display_stats(outside), "original": display_stats(profit_stats(original_trades)),
                             "without_best_window": without_best}
        if checkpoints is not None:
            summary["result"]["rechecks"] = display_stats(profit_stats(recheck_trades, stake=risk_stake))
    return summary


class GateWalkForward:
    def __init__(self, history, *, research=None):
        self.history = history
        self.research = research
        self._condition = Condition()
        self._changed = Event()
        self._version = 0
        self._state = replay_windows([], 0, checkpoints={})
        self._updated_at = None
        self._error = None

    def refresh(self):
        with closing(self.history.connect()) as db:
            db.execute("BEGIN")
            now = time.time()
            congestion_at = congestion_reader(db)
            rows = db.execute(PREVIEW_ROWS, (str(MIN_ENTRY_USDT), MIDDLE.last))
            samples = stage_samples(rows, congestion_at=congestion_at, middle_interval=CHECKPOINT_SECONDS)[MIDDLE.key]
            larger_stake = stage_samples(stake_rows(db, MIDDLE.last), congestion_at=congestion_at,
                                         middle_interval=CHECKPOINT_SECONDS)[MIDDLE.key]
            research = self.research.analyze(db, now, samples, congestion_at) if self.research else None
        report = self.replay(samples, now, MIN_ENTRY_USDT)
        if research is not None:
            report["research"] = research
        report["ten_usdt"] = self.replay(larger_stake, now, STAKE)
        with self._condition:
            self._state = report
            self._updated_at = int(now)
            self._error = None
            self._version += 1
            self._condition.notify_all()

    @staticmethod
    def replay(samples, now, stake):
        checkpoints = {start: tuple(group) for start, group in groupby(samples, key=lambda row: row.quote.start)}
        return replay_windows([group[0] for group in checkpoints.values()], now, checkpoints=checkpoints, stake=stake)

    def state(self):
        with self._condition:
            return self._snapshot()

    def _snapshot(self):
        return {**self._state, "updated_at": self._updated_at, "refresh_seconds": REFRESH, "error": self._error}

    def request_refresh(self):
        self._changed.set()

    def notify_snapshot_changed(self):
        with self._condition:
            self._version += 1
            self._condition.notify_all()

    def wait_next(self, version):
        with self._condition:
            self._condition.wait_for(lambda: self._version != version, timeout=10)
            return self._version, self._snapshot()

    def run(self, stop):
        while not stop.is_set():
            self._changed.clear()
            try:
                self.refresh()
            except (sqlite3.Error, ValueError) as exc:
                with self._condition:
                    self._error = str(exc)
                    self._version += 1
                    self._condition.notify_all()
            self._changed.wait(REFRESH)
