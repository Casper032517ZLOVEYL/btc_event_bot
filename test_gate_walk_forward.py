import json
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .gate_stake import reprice_preview
from .gate_twap import PERIOD, GateHistory, Quote, Sample, select_entry_rule
from .gate_walk_forward import (
    GateWalkForward, WINDOW, calibrate, efficiency, profit_stats, replay_windows, simulate_checkpoints,
)
from .test_gate_twap import START

ROUNDS_PER_WINDOW = WINDOW // PERIOD


def sample(index):
    start = START + index * PERIOD
    up = index % 2 == 0
    quote = Quote(start, start + 120, Decimal("50000"), Decimal("50400" if up else "49600"),
                  Decimal(5), Decimal(9), Decimal(9), "gate-preview")
    return Sample(quote, quote.features(), "up" if up else "down", start + PERIOD + 5)


class GateWalkForwardTest(unittest.TestCase):
    def test_ten_usdt_reprices_multiple_levels_and_checks_depth(self):
        preview = {"version": 1, "fee_coefficient": "0", "quantity_step": "0.01", "min_quantity": "6",
                   "sides": {"up": {"asks": [["0.40", "15"], ["0.50", "50"]]},
                             "down": {"asks": [["0.60", "9"]]}}}
        quotes = reprice_preview(json.dumps(preview))
        self.assertEqual(quotes["up"], ("23", True))
        self.assertFalse(quotes["down"][1])
        del preview["sides"]["down"]["asks"]
        self.assertIsNone(reprice_preview(json.dumps(preview)))

    def test_fixed_stake_drawdown_uses_equity_peak_and_counts_gross_profit_and_loss(self):
        stats = profit_stats([(1, True, Decimal(10)), (2, False, Decimal(-10)),
                              (3, False, Decimal(-10))], stake=10)
        self.assertEqual((stats["profit"], stats["loss"], stats["net"]), (10, 20, -10))
        self.assertEqual(stats["drawdown_rate"], 1)

    def test_rechecks_use_first_eligible_preview_and_count_at_most_one_trade(self):
        row = sample(0)
        first = replace(row, quote=replace(row.quote, up_available=False))
        eligible = replace(row, quote=replace(row.quote, at=row.quote.at + 30))
        later = replace(row, quote=replace(row.quote, at=row.quote.at + 60, up_payout=Decimal(12)))
        rules = {"up": (0.5, 0.60), "down": (0.5, 0.60)}
        with patch("btc_event_bot.gate_walk_forward.model_probability", return_value=0.8):
            trades = simulate_checkpoints("original", (), rules, [first],
                                          {row.quote.start: (first, eligible, later)})
        self.assertEqual(trades, [(eligible.quote.at, True, Decimal(4))])

    def test_holdout_outcomes_do_not_change_frozen_entry_rules(self):
        samples = [sample(index) for index in range(4 * ROUNDS_PER_WINDOW)]
        first_test = 3 * ROUNDS_PER_WINDOW
        changed = samples[:first_test] + [
            replace(row, actual="down" if row.actual == "up" else "up") for row in samples[first_test:]
        ]
        now = START + 4 * WINDOW + 10
        calibrate.cache_clear()
        with patch("btc_event_bot.gate_twap.select_entry_rule", wraps=select_entry_rule) as before:
            original = replay_windows(samples, now)["recent"][0]
        calibrate.cache_clear()
        with patch("btc_event_bot.gate_twap.select_entry_rule", wraps=select_entry_rule) as after:
            flipped = replay_windows(changed, now)["recent"][0]
        self.assertTrue(before.call_args_list)
        self.assertEqual(before.call_args_list, after.call_args_list)
        self.assertEqual(original["inside"], flipped["inside"])
        self.assertEqual(original["outside"]["trades"], flipped["outside"]["trades"])
        self.assertGreater(original["outside"]["net"], 0)
        self.assertLess(flipped["outside"]["net"], 0)
        self.assertEqual(original["calibration"], ROUNDS_PER_WINDOW - 1)

    def test_reports_profit_efficiency_after_three_equal_nonoverlapping_windows(self):
        samples = [sample(index) for index in range(6 * ROUNDS_PER_WINDOW)]
        incomplete = replay_windows(samples[:5 * ROUNDS_PER_WINDOW], START + 5 * WINDOW + 10)
        self.assertIsNone(incomplete["wfe"])
        result = replay_windows(samples, START + 6 * WINDOW + 10)
        self.assertEqual((result["windows"], result["profitable_windows"]), (3, 3))
        self.assertEqual([window["start"] for window in reversed(result["recent"])],
                         [START + WINDOW * offset for offset in (3, 4, 5)])
        self.assertGreater(result["result"]["without_best_window"], 0)
        self.assertAlmostEqual(result["wfe"], ROUNDS_PER_WINDOW / (ROUNDS_PER_WINDOW - 1), places=5)
        json.dumps(result, allow_nan=False)

    def test_wfe_is_unavailable_when_calibration_profit_depends_on_its_best_window(self):
        in_sample = [{"trades": 20, "net": Decimal(net)} for net in (90, 2, -1)]
        out_sample = [{"trades": 20, "net": Decimal(net)} for net in (45, 4, 1)]
        value, reason = efficiency(in_sample, out_sample)
        self.assertIsNone(value)
        self.assertIn("扣除最赚钱的校准窗口", reason)

    def test_pending_official_result_withholds_window_and_drawdown_tracks_running_peak(self):
        samples = [sample(index) for index in range(4 * ROUNDS_PER_WINDOW)]
        samples[-1] = replace(samples[-1], actual=None, settled_at=None)
        result = replay_windows(samples, START + 4 * WINDOW + 10)
        self.assertEqual(result["windows"], 0)
        self.assertEqual(result["recent"][0]["status"], "等待 Gate 官方结算")
        self.assertEqual(profit_stats([(1, True, Decimal(4)), (2, False, Decimal(-5)), (3, True, Decimal(4))]),
                         {"trades": 3, "hits": 2, "net": 3, "drawdown": 5})

    def test_live_progress_counts_a_trade_only_after_official_settlement(self):
        first_test = 3 * ROUNDS_PER_WINDOW
        samples = [sample(index) for index in range(first_test + 2)]
        now = samples[-1].settled_at + 1
        waiting = replay_windows([*samples[:-1], replace(samples[-1], actual=None, settled_at=None)], now)
        checkpoints = {row.quote.start: (row,) for row in samples}
        settled = replay_windows(samples, now, checkpoints=checkpoints)
        self.assertEqual((waiting["active"]["paired"], waiting["active"]["quoted"]), (1, 2))
        self.assertEqual(waiting["active"]["provisional"]["net"], 4)
        self.assertEqual(settled["active"]["provisional"]["net"], 8)
        self.assertEqual(settled["active"]["rechecks"], settled["active"]["provisional"])
        self.assertEqual(settled["latest_settlement_at"], samples[-1].settled_at)
        self.assertEqual(settled["windows"], 0)
        self.assertIsNone(settled["result"])
        self.assertIsNone(settled["wfe"])

    def test_reads_only_confirmed_official_outcomes_from_five_usdt_previews(self):
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            with closing(history.connect()) as db, db:
                for index, source, cost in [(0, "gate-preview", 5), (1, "manual", 5), (2, "gate-preview", 10),
                                            (3, "gate-preview", 5)]:
                    row = sample(index)
                    history._quote(db, replace(row.quote, source=source, cost=Decimal(cost)))
                    if index < 3:
                        history.record_official_outcome(db, row.quote.start, row.quote.target, row.actual, row.settled_at)
                    else:
                        db.execute("UPDATE rounds SET settlement = '50001', settled_at = ? WHERE start = ?",
                                   (row.settled_at, row.quote.start))
                for index, offset in [(0, 5), (0, 30), (3, 30)]:
                    row = sample(index)
                    history._quote(db, replace(row.quote, at=row.quote.at + offset))
            replay = GateWalkForward(history)
            with patch("btc_event_bot.gate_walk_forward.time.time", return_value=START + 5 * PERIOD):
                replay.refresh()
            self.assertEqual(replay.state()["paired"], 1)
            self.assertEqual(replay.state()["rounds_with_rechecks"], 1)
            self.assertIsNone(replay.state()["wfe"])
