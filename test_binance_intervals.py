from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from . import binance_intervals as bi
from .binance_contracts import BinanceContracts

S = 1800000000


class IntervalTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "index.sqlite3"
        self.c = BinanceContracts(self.path, now=S - 1)

    def enter(self, t, price, bias):
        f = dict(
            fresh=True,
            at=t - 2,
            book_at=t - 1,
            reason="mixed",
            bias=bias,
            side=None,
            count=5,
            loc=0.1 if bias > 0 else 0.9 if bias < 0 else 0.5,
            wave={"stage": "2"},
        )
        with patch.object(self.c.spot, "snapshot", return_value=f):
            self.c.observe(t - 1, price + 1)
        self.c.observe(t, price)

    def test_slots(self):
        t = S
        for delta in [210, 210, 180] * 4:
            self.assertEqual(bi.slot(t), t)
            self.assertEqual(bi.next_slot(t), t + delta)
            self.assertEqual(bi.slot(t + delta - 0.1), t)
            t += delta

    def test_overlapping_forecasts_and_restart(self):
        self.enter(S, 100, 1)
        self.enter(S + 210, 120, -1)
        self.enter(S + 420, 130, 1)
        self.c = BinanceContracts(self.path, now=S + 530)
        self.assertEqual(self.c.state(S + 531)["sequence"]["current"]["side"], "up")
        self.enter(S + 600, 110, -1)
        self.enter(S + 810, 121, 1)
        self.enter(S + 1020, 130, -1)
        s = self.c.state(S + 1022)["sequence"]
        self.assertEqual((s["hits"], s["samples"], s["ties"]), (1, 2, 1))
        self.assertEqual([r["hit"] for r in s["rows"]], [None, None, None, None, 0, 1])
        self.assertEqual(s["rows"][-1]["accuracy"], 1)
        self.assertEqual(s["rows"][-2]["accuracy"], 0.5)
        self.assertEqual(s["rows"][-2]["settle"], 121)
        self.assertEqual(s["groups"]["0"]["accuracy"], 1)
        self.assertEqual(s["groups"]["210"]["accuracy"], 0)
        self.assertEqual(s["rows"][-1]["method"], "votes")
        self.assertEqual(s["rows"][-1]["caution"], "mixed")

    def test_late_input_not_scored(self):
        self.enter(S, 101, 1)
        self.c.observe(S + 209, 102, received=S + 210)
        self.c.observe(S + 210, 103)
        self.c.observe(S + 602, 120)
        s = self.c.state(S + 603)["sequence"]
        self.assertEqual(len(s["rows"]), 1)
        self.assertIsNone(s["rows"][0]["settle"])
        self.assertEqual((s["samples"], s["missing"]), (0, 1))

    def test_duplicate_cannot_change_direction_or_price(self):
        self.enter(S, 100, -1)
        self.c.observe(S + 0.3, 111)
        r = self.c.state(S + 5)["sequence"]["current"]
        self.assertEqual((r["entry"], r["side"]), (100, "down"))
        self.assertLess(r["captured"], S)

    def test_tiebreaks_and_missing_data(self):
        self.assertEqual(bi.forecast({"bias": 0, "loc": 0.1}, "up", 90, 100), ("up", "index"))
        self.assertEqual(bi.forecast({"loc": 0.9}, None, 90, 100), ("down", "momentum"))
        self.assertEqual(bi.forecast({}, None, 90, 100), (None, None))
        self.assertEqual(bi.forecast({}, None, 90, None), (None, None))
        self.assertEqual(bi.forecast({"bias": 1, "loc": 0.5}, "up", 90, 100), (None, None))
        self.assertEqual(bi.forecast({"bias": 1, "loc": 0.1}, "up", 90, 100), ("up", "votes"))
        self.assertEqual(bi.forecast({"bias": -1, "loc": 0.9}, None, 90, 100), ("down", "votes"))

    def test_location_gate_clears_wave_only_caution_on_extreme_vote(self):
        f = dict(
            fresh=True, at=S - 2, book_at=S - 1, reason="location",
            bias=-1, side=None, count=7, loc=0.9, wave={"stage": "4"},
        )
        with patch.object(self.c.spot, "snapshot", return_value=f):
            self.c.observe(S - 1, 101)
        self.c.observe(S, 100)
        current = self.c.state(S + 1)["sequence"]["current"]
        self.assertEqual((current["side"], current["method"]), ("down", "votes"))
        self.assertIsNone(current["caution"])
