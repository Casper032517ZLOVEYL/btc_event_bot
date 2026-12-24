import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from . import v16_policy as p, v16_replay as v, v16_events as events, v6_policy
from .test_v14 import signal, position, advance
from .v4_replay import Event
from .v14_policy import CHECKEXIT
import numpy as np


def candles():
    b = [[j * 300, 100, 101, 99, 100, 10] for j in range(144)]
    b[-2][4] = 100.1
    b[-1][4] = 99.9
    return b


class Entry(unittest.TestCase):
    def test_reversal_and_trend(self):
        b = candles()
        self.assertTrue(p.rebound(b))
        self.assertFalse(p.rebound(b[1:]))
        for i, k, val in ((-2, 4, 100), (-1, 1, 99.9), (-49, 4, 99.9)):
            c = candles()
            c[i][k] = val
            self.assertFalse(p.rebound(c))

    def test_room_is_limited_by_low_and_typical_move(self):
        b = candles()
        self.assertAlmostEqual(p.room(b), 0.9)
        b[-2][3] = 80
        self.assertAlmostEqual(p.room(b), 0.9)
        b[-4][3] = 80
        self.assertAlmostEqual(p.room(b), 2)
        with self.assertRaises(ValueError):
            p.room(b[:-1])

    def test_cost_includes_two_sides_spread_ticks_and_missed_move(self):
        s = signal()
        cost = p.cost(100, 0.01, 0.02)
        self.assertAlmostEqual(cost, 2 * 100 * (p.FEE + p.SLIP) + 0.04)
        self.assertAlmostEqual(p.ratio(s, 3 * cost, 0.01, [10999, 99.98, 100], 11), 3)
        self.assertLess(p.ratio(s, 3 * cost, 0.01, [10999, 99.97, 99.99], 11), 3)
        self.assertLess(p.ratio(s, 3 * cost, 0.01, [10999, 99.97, 100], 11), 3)
        for px in (0, float("nan"), float("inf"), -1):
            with self.assertRaises(ValueError):
                p.cost(px, 0.01, 0.01)

    def test_quote_must_be_observable(self):
        for stamp, lag in ((11000, 11), (6000, 11), (13999, 14), (9999, 10)):
            with self.assertRaises(ValueError):
                p.ratio(signal(), 1, 0.01, [stamp, 99, 100], lag)

    def test_only_pre_submission_data(self):
        books = np.zeros((100, 7))
        books[64:] = np.nan
        volumes = np.ones((33, 2))

        def verify(s, q, v):
            self.assertEqual(q.shape, (13, 7))
            self.assertTrue(np.isfinite(q).all())
            self.assertEqual(v.shape, (32, 2))
            return 13

        with patch.object(events.d.Clock, "confirmed", return_value=signal()), patch.object(
            events, "first_update", side_effect=verify
        ):
            self.assertEqual(events.confirm(None, books, volumes, dict(tickSz=0.01))[1], 13)

    def test_uses_closed_hour(self):
        hours = [[i * 3600, 100, 101, 99, 100, 1] for i in range(145)]
        selected = p.closed(hours, (144 * 3600 + 2700) // 3600 * 3600, 3600)
        self.assertEqual(selected[-1][0], 143 * 3600)
        hours[-1][4] = 500
        self.assertEqual(selected[-1][4], 100)


class Replay(unittest.TestCase):
    def test_quarter_hour_position_and_review(self):
        s = replace(signal(), at=900, features=signal().features[:-1] + (100.0,))
        q = np.zeros((1800, 7))
        q[:, 0] = (np.arange(len(q)) + 901) * 1000 - 1
        q[:, 1:] = [99.99, 100, 100, 100, 500, 500]
        q[11:, 1:3] = [100.1, 100.11]
        e = Event(
            s,
            dict(tickSz=0.01, ctVal=0.01, lotSz=1, minSz=1),
            q,
            11,
            {},
            {k: (99, 101) for k in range(900, 2701, 300)},
            28800,
        )
        row = v.run_one([e], {("BTC", 900): 3}, 0, 18000, "v16")["records"][0]
        self.assertEqual(
            (row["signal"], row["at"], row["closed"], row["reason"]), (900, 912, 2700, CHECKEXIT)
        )
        for bad in (2.999, float("nan")):
            with self.assertRaises(ValueError):
                v.run_one([e], {("BTC", 900): bad}, 0, 18000, "v16")

    def test_unchanged_risk_and_funding(self):
        self.assertIs(v.r.policy.Engine("v11").sizing, v6_policy.sizing)
        x = position("v11", calendar=3600)
        self.assertEqual(advance(x, 3540, 100.5)[1], "资金费前退出")
        self.assertEqual(advance(position("v11"), 1800, 102.2)[1], "止损")
        self.assertEqual(advance(position("v11"), 1800, 99.7, force="风险暂停")[1], "风险暂停")

    def test_splits_and_no_lookahead(self):
        self.assertLess(v.TEST[1], v.data.prev.START - 6 * 86400)
        for pair in (v.DEV, v.TEST):
            blocks = v.parts(pair)
            self.assertEqual(len(blocks), 3)
            self.assertEqual(blocks[0][0], pair[0])
            self.assertEqual(blocks[2][1], pair[1])
            self.assertEqual(blocks[1], (blocks[0][1], blocks[2][0]))
        e = SimpleNamespace(s=SimpleNamespace(at=900), calendar=28800)
        self.assertFalse(v.r.partition([e], 0, 15300, 240))
        self.assertTrue(v.r.partition([e], 0, 15301, 240))

    def test_zero_fills_and_corrupt_costs(self):
        self.assertIsNone(v.efficiency(dict(gross=0, net=0)))
        rows = {k: v.evaluate((k, [], {}, v.TEST)) for k in ("v11", "v16")}
        self.assertIn("Under 300 out-of-sample fills", v.issues(rows, v.TEST))
        rows["v16"]["blocks"][0]["metrics"]["triple_flags"] = {"possible_liquidation": 1}
        self.assertIn("Risk or data failure", v.issues(rows, v.TEST))
