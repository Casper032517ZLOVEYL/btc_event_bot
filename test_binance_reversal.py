"""Simulation fixtures with no network calls or orders."""

import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from . import binance_reversal as rev, binance_intervals as slots, binance_wave as wave
from .binance_contracts import BinanceContracts
from .validate_binance_reversal import examples

S = 1800000000
PRIOR = {"until": S - 86400, "groups": {"wide:up:3": [70, 100], "wide:down:3": [70, 100]}}


def confirmed_bar(sign):
    return dict(
        reversal=dict(
            regime="wide",
            change=sign,
            ema_turn=sign,
            kdj_turn=sign,
            macd_turn=sign,
            boll=-0.7 * sign,
            volume=1.1,
            flow=0.2 * sign,
        ),
        direction_inputs={"close": 100, "asof": 0},
        depth={"buy": 0.5 + sign * 0.1},
    )


def sample(t, sign=1):
    return dict(
        **confirmed_bar(sign),
        loc=0.09 if sign == 1 else 0.91,
        fresh=True,
        at=t,
        book_at=t,
        asof=t // 60 * 60,
        reason="mixed",
        bias=sign,
        side=None,
        count=6,
        wave={"stage": "2"}
    )


def settle(db, i, payoff, method="index"):
    t = S + 450 * i
    db.execute(
        "INSERT INTO interval_calls VALUES (?,?,?,?,?,?,100,?,?,?)",
        (t, t - 1, "up", method, 6, None, t, 100 + payoff, t + 600.1),
    )


class ReversalTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(slots.SCHEMA + rev.SCHEMA)
        self.risk = rev.update_risk(self.db, S)

    def test_regime_detection(self):
        cases = {
            "uptrend": range(100),
            "downtrend": range(100, 0, -1),
            "narrow": [1] * 100,
            "wide": [abs(i % 12 - 6) for i in range(100)],
        }
        for expected, values in cases.items():
            rows = [(60 * i, 100 + x, 100.2 + x, 99.8 + x, 100 + x, 1, 10, 5) for i, x in enumerate(values)]
            self.assertEqual(wave.indicators(rows)["reversal"]["regime"], expected)

    def test_confirmations_and_pressure_are_required(self):
        for sign in (1, -1):
            f = sample(S, sign)

            def code():
                return rev.evaluate(f, self.risk, PRIOR["groups"])["reason"]

            self.assertIsNone(code())
            for k, v in (("regime", "narrow"), ("change", 0), ("volume", 0), ("flow", 0), ("boll", 0)):
                with patch.dict(f["reversal"], {k: v}):
                    self.assertIsNotNone(code())
            with patch.dict(f["reversal"], {"kdj_turn": 0, "macd_turn": 0}):
                self.assertEqual(code(), "momentum")
            with patch.dict(f, {"depth": {"buy": 0.5}}):
                self.assertEqual(code(), "book")
            with patch.dict(f, {"fresh": False}):
                self.assertEqual(code(), "stale")

    def test_shrinkage_minimum_cost_and_no_future_labels(self):
        self.assertEqual(rev.estimate(19, 19), (None, None))
        self.assertEqual(rev.history(self.db, PRIOR, PRIOR["until"] - 1), {})
        decision = rev.evaluate(sample(S), self.risk, {"wide:up:3": (57, 100)})
        self.assertAlmostEqual(decision["probability"], 67 / 120)
        self.assertGreater(decision["probability"] * 1.8 - 1, 0)
        self.assertEqual(decision["reason"], "ev")
        rev.remember(self.db, S, S - 60, sample(S), decision, None)
        rev.mark(self.db, S, S + 0.1, 100)
        rev.mark(self.db, S + 600, S + 600.3, 101)
        rev.mark(self.db, S + 600, S + 600.4, 99)
        self.assertEqual(rev.history(self.db, PRIOR, S + 600.2)["wide:up:3"], [70, 100])
        self.assertEqual(rev.history(self.db, PRIOR, S + 601)["wide:up:3"], (71, 101))
        self.assertEqual(rev.history(self.db, PRIOR, S + 601)["wide:down:3"], [70, 100])

    def test_all_methods_pause_across_restart_and_wait_for_distinct_fresh_extreme(self):
        for i, (payoff, method) in enumerate(
            [(-1, "votes"), (0, "index"), (-1, "wave"), (-1, "momentum"), (1, "votes")]
        ):
            settle(self.db, i, payoff, method)
        self.assertEqual(rev.update_risk(self.db, S + 1950)["streak"], 2)
        state = rev.update_risk(self.db, S + 1951)
        self.assertTrue(state["paused"])
        self.assertEqual(rev.evaluate(sample(S), state, PRIOR["groups"])["reason"], "paused")
        self.assertTrue(rev.update_risk(self.db, S + 2500, (S + 2490, 0.99))["paused"])
        self.assertFalse(rev.update_risk(self.db, S + 2600, (S + 2500, 0.5))["left_zone"])
        self.assertTrue(rev.update_risk(self.db, S + 2700, (S + 2700, 0.5))["left_zone"])
        self.assertTrue(rev.update_risk(self.db, S + 2701, (S + 2700, 0.05))["paused"])
        state = rev.update_risk(self.db, S + 2760, (S + 2760, 0.05))
        self.assertFalse(state["paused"])
        self.assertEqual(rev.update_risk(self.db, S + 3000)["streak"], 0)

    def test_pause_integration_and_full_forecast_is_independent(self):
        with TemporaryDirectory() as folder, patch.object(rev, "load_calibration", return_value=PRIOR):
            path = Path(folder) / "btc.sqlite3"
            c = BinanceContracts(path, now=S - 4000)
            with closing(c.connect()) as db, db:
                for i in (-6, -5, -4):
                    settle(db, i, -1)
            c = BinanceContracts(path, now=S - 80)
            for t in (S - 60, S - 1):
                with patch.object(c.spot, "snapshot", return_value=sample(t)):
                    c.observe(t, 100)
            c.observe(S, 100)
            q = c.state(S + 1, compact=True)["sequence"]
            self.assertTrue(q["strategy"]["paused"])
            self.assertEqual(len(q["rows"]), 3)
            self.assertEqual(q["predictions"]["rows"][0]["start"], S)
            self.assertIsNone(c.entry_preview[2])
            c.spot.features = {"asof": S + 60, "loc": 0.5}
            c.spot.at = S + 60
            c.observe(S + 60, 100)
            c = BinanceContracts(path, now=S + 80)
            self.assertTrue(c.risk["left_zone"])
            c.spot.features = {"asof": S + 120, "loc": 0.1}
            c.spot.at = S + 120
            c.observe(S + 120, 100)
            self.assertFalse(c.risk["paused"])

    def test_same_time_retains_opposite_sides_and_independent_scores(self):
        with TemporaryDirectory() as folder, patch.object(rev, "load_calibration", return_value=PRIOR):
            c = BinanceContracts(Path(folder) / "btc.sqlite3", now=S - 100)
            for t in (S - 60, S - 1):
                with patch.object(c.spot, "snapshot", return_value=sample(t)), patch.object(
                    c, "_model_probability", return_value=0.45
                ):
                    c.observe(t, 100)
            c.observe(S, 100)
            c.observe(S + 600, 101)
            for compact in (True, False):
                q = c.state(S + 601, compact=compact)["sequence"]
                self.assertEqual([(r["side"], r["hit"]) for r in q["rows"]], [("up", 1)])
                self.assertEqual([(r["side"], r["hit"]) for r in q["predictions"]["rows"]], [("down", 0)])
                self.assertEqual((q["hits"], q["predictions"]["hits"]), (1, 0))

    def test_book_failure_at_final_revokes_early_pass(self):
        with TemporaryDirectory() as folder, patch.object(rev, "load_calibration", return_value=PRIOR):
            c = BinanceContracts(Path(folder) / "btc.sqlite3", now=S - 100)
            with patch.object(c.spot, "snapshot", return_value=sample(S - 60)):
                c.observe(S - 60, 100)
                self.assertEqual(c.state(S - 60)["sequence"]["preview"], "up")
            with patch.object(c.spot, "snapshot", return_value=dict(sample(S - 1), depth={"buy": 0.2})):
                c.observe(S - 1, 100)
            c.observe(S, 100)
            self.assertFalse(c.state(S + 1)["sequence"]["rows"])

    def test_notice_waits_for_correct_closed_minute(self):
        with TemporaryDirectory() as folder, patch.object(rev, "load_calibration", return_value=PRIOR):
            c = BinanceContracts(Path(folder) / "btc.sqlite3", now=S - 100)
            with patch.object(c.spot, "snapshot", return_value=dict(sample(S - 60), asof=S - 120)):
                c.observe(S - 60, 100)
            self.assertIsNone(c.entry_preview)
            with patch.object(c.spot, "snapshot", return_value=sample(S - 59)):
                c.observe(S - 59, 100)
            self.assertEqual(c.entry_preview[2], "up")

    def test_archive_no_half_minute_rounding_or_future_bars(self):
        bars = {t: (t, 100, 101, 90, 100, 1, 10, 5) for t in range(S - 241 * 60, S + 600, 60)}
        prices = {t: 100 + (t - S) for t in range(S, S + 601, 60)}
        before = list(examples(prices, bars, S, S + 900))
        self.assertEqual(len(before), 1)
        bars[S - 60] = None
        self.assertEqual(before, list(examples(prices, bars, S, S + 900)))
        del prices[S + 600]
        self.assertFalse(list(examples(prices, bars, S, S + 900)))
