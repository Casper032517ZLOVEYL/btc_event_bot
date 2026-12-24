import json
import sqlite3
import unittest
from unittest.mock import patch
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from .binance_events import (
    DURATION,
    FILTER_QUANTILE,
    VERSION,
    BinanceEvents,
    build,
    candidate,
    counts,
    examples,
    features,
    parse_tick,
    passed,
    beijing_day,
    DAILY_ENTRY,
    valid_model,
)
from .signals import Example, accuracy

T = 1797120000


def tick(t, value):
    return {
        "e": "markPriceUpdate",
        "E": int(t * 1000),
        "i": str(value),
        "p": "98765",
        "s": "BTCUSDT",
        "st": 1,
    }


def model(hits=98):
    group = {s: asdict(accuracy(100, hits)) for s in ("up", "down")}
    return dict(
        version=VERSION,
        weights=[0.4] + [0] * 7,
        cutoffs={"up": 0.02, "down": 0.02},
        start=T - 300,
        test_start=T - 100,
        valid_start=T - 200,
        end=T,
        calibration=group,
        holdout=group,
    )


class BinanceTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        self.save()

    def save(self, hits=98):
        self.path.with_suffix(".binance.json").write_text(json.dumps(model(hits)))

    def test_index_only_clock_and_symbol(self):
        packet = tick(T, 50000)
        self.assertEqual(parse_tick(packet, T + 0.2), (T, 50000))
        for bad in [
            dict(packet, s="ETHUSDT"),
            dict(packet, st=2),
            dict(packet, i="nan"),
            dict(packet, E=(T - 6) * 1000),
            dict(packet, E=(T + 2) * 1000),
        ]:
            with self.assertRaises(ValueError):
                parse_tick(bad, T)

    def test_no_lookahead_or_missing_observations(self):
        data = {T + i * 60: 50000 + i for i in range(-10, 13)}
        x = features(data, T)
        data[T + 60] = 99999
        self.assertEqual(features(data, T), x)
        self.assertEqual(list(examples(data, T, T + 11 * 60)), [])
        self.assertEqual(list(examples(data, T, T + 12 * 60))[0].outcome, 0.0)
        del data[T + 300]
        self.assertEqual(list(examples(data, T, T + 12 * 60)), [])
        del data[T - 180]
        self.assertIsNone(features(data, T))

    def test_hits_are_disjoint_across_sides_and_ties_are_misses(self):
        rows = [(T, 0.8, 1), (T + 60, 0.2, 0), (T + DURATION, 0.1, 0.5)]
        group = counts(rows, dict(up=0, down=0))
        self.assertEqual(group["up"]["hits"], 1)
        self.assertEqual((group["down"]["hits"], group["down"]["samples"]), (0, 1))

    def test_confidence_floor(self):
        for n, h in [(99, 99), (100, 90), (100, 95)]:
            self.assertFalse(passed(asdict(accuracy(n, h))))
        self.assertTrue(passed(asdict(accuracy(100, 98))))
        self.assertFalse(passed({"samples": 100, "lower": 0.90}))
        self.assertTrue(passed({"samples": 100, "lower": 0.90001}))
        invalid = model(50)
        invalid["holdout"]["up"]["lower"] = 1
        with self.assertRaises(ValueError):
            valid_model(invalid)

    def test_filter_uses_calibration_q85_for_both_sides(self):
        def block(scale):
            return [Example(T + i * 600, (scale * (i + 1),), float(i % 2 == 0)) for i in range(2000)]

        training = [Example(T, (0,), 1)] * 5000
        selection = block(0.0001)
        holdout = block(0.0002)
        with patch(
            __package__ + ".binance_events.examples", side_effect=[training, selection, holdout]
        ), patch(__package__ + ".binance_events.fit", return_value=[0.0] * 8), patch(
            __package__ + ".binance_events.probability",
            side_effect=lambda w, x: 0.5 + (x[0] if round(x[0] * 10000) % 2 else -x[0]),
        ):
            built = build({T - 150 * 86400: 50000, T: 50000})
        self.assertEqual(FILTER_QUANTILE, 0.85)
        self.assertEqual(built["quantile"], FILTER_QUANTILE)
        self.assertAlmostEqual(built["cutoffs"]["down"], 0.1701)
        self.assertEqual(built["cutoffs"]["up"], built["cutoffs"]["down"])
        self.assertEqual(sum(m["samples"] for m in built["calibration"].values()), 300)
        self.assertIsNone(candidate(0.67, built["cutoffs"]))
        self.assertEqual(candidate(0.68, built["cutoffs"]), "up")

    def test_single_round_on_restart_and_isolated_model_runs(self):
        self.save(52)
        live = BinanceEvents(self.path)
        for i in range(21):
            t = T + i * 60
            live.observe(tick(t, 50000 + i), t)
        restored = BinanceEvents(self.path)
        restored.observe(tick(t + 0.5, 49123), t + 0.5)
        self.assertNotIn("simulation", restored.state(t + 1))
        self.assertNotIn("price", restored.state(t + 7))
        with sqlite3.connect(live.path) as db:
            self.assertEqual(db.execute("SELECT price FROM opens WHERE t=?", (t,)).fetchone()[0], 50020)
            self.assertGreater(db.execute("SELECT count(*) FROM predictions").fetchone()[0], 0)
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertFalse(any(name.startswith(("binance_paper", "binance_wallet")) for name in tables))
        self.save(54)
        other = BinanceEvents(self.path)
        self.assertEqual(other.state(t)["report"]["forward"]["samples"], 0)

    def test_daily_limit_and_beijing_midnight_after_restart(self):
        self.save(100)
        live = BinanceEvents(self.path)
        day = beijing_day(T) + 86400
        with sqlite3.connect(live.path) as db:
            db.executemany(
                "INSERT INTO predictions VALUES (?,?,'up',100,1)",
                [(live.run_id, T - 1200 * (i + 1)) for i in range(100)],
            )
        for t in range(day - 1860, day, 60):
            live.observe(tick(t, 50000 + (t - day) / 60), t)
        day_entries = live.state(day - 1)["daily"]["entries"]
        self.assertEqual(len(day_entries), 2)
        self.assertIsNone(live.state(day - 1)["direction"])
        self.assertEqual(live.state(day)["daily"]["entries"], [])
        with patch("time.time", return_value=day - 1):
            restored = BinanceEvents(self.path)
        self.assertEqual(restored.state(day - 1)["daily"]["entries"], day_entries)
        for t in range(day, day + 1260, 60):
            restored.observe(tick(t, 50000 + (t - day) / 60), t)
        self.assertEqual(len(restored.state(t)["daily"]["entries"]), 2)
        with sqlite3.connect(live.path) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM published WHERE kind=?", (DAILY_ENTRY,)).fetchone()[0],
                4,
            )

    def test_background_candidates_and_old_watch_do_not_publish(self):
        self.save(89)
        live = BinanceEvents(self.path)
        for i in range(32):
            t = T + 60 * i
            live.observe(tick(t, 50000 + i), t)
            state = live.state(t)
            self.assertIsNone(state["direction"])
            self.assertNotIn("reference_at", state)
            self.assertEqual(state["daily"]["entries"], [])
        self.assertEqual(live.state(t)["report"]["forward"]["hits"], 2)
        with sqlite3.connect(live.path) as db:
            db.execute("INSERT INTO published VALUES (?,?,'watch')", (live.run_id, T + 600))
        with patch("time.time", return_value=t):
            restored = BinanceEvents(self.path)
        self.assertEqual(restored.state(t)["daily"]["entries"], [])

    def test_missing_forward_keeps_gate_closed(self):
        live = BinanceEvents(self.path)
        for i in range(22):
            t = T + 60 * i
            live.observe(tick(t, 50000 + i), t)
            self.assertIsNone(live.state(t)["direction"])
        self.assertEqual(live.state(t)["report"]["forward"]["hits"], 1)
        other = BinanceEvents(self.path)
        self.assertEqual(other.state(t)["report"]["forward"]["samples"], 1)
        with sqlite3.connect(live.path) as db:
            self.assertEqual(db.execute("select count(*) from predictions").fetchone()[0], 2)

    def test_missing_start_is_not_backfilled(self):
        live = BinanceEvents(self.path)
        for i in range(22):
            t = T + 60 * i + (3 if i == 11 else 0)
            live.observe(tick(t, 50000 + i), t)
        self.assertEqual(live.state(t)["report"]["forward"]["samples"], 0)
        self.assertEqual(live.state(t + 6)["daily"]["entries"], [])

    def test_positive_case_and_expiry(self):
        live = BinanceEvents(self.path)
        with sqlite3.connect(live.path) as db:
            db.executemany(
                "INSERT INTO predictions VALUES (?,?,'up',100,1)",
                [(live.run_id, T - 1200 * (i + 1)) for i in range(100)],
            )
        for i in range(11):
            t = T + 60 * i
            live.observe(tick(t, 50000 + i), t)
        self.assertEqual(live.state(t)["direction"], "up")
        self.assertNotIn("watch_side", live.state(t))
        self.assertEqual(live.state(t)["reference_at"], t + 60)
        self.assertIsNone(live.state(t + 6)["direction"])
        self.assertNotIn("price", live.state(t + 6))
        live.observe(tick(t + 7, 50001), t + 7)
        self.assertIsNone(live.state(t + 7)["direction"])

    def test_fresh_trend_is_not_entry(self):
        self.save(53)
        live = BinanceEvents(self.path)
        for i in range(301):
            live.observe(tick(T + i, 50000 + i), T + i)
        live.observe(tick(T + 299, 1), T + 300)
        state = live.state(T + 300)
        self.assertEqual((state["change1"], state["change5"]), (60, 300))
        self.assertIsNone(state["direction"])
        self.assertIn("90%", state["reason"])
