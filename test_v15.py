import unittest
from dataclasses import replace
from unittest.mock import patch
import numpy as np
from . import v15_replay as v, v15_events as inputs, v6_policy
from .test_v14 import signal, position, advance


def short(flow=0.20, minute=0.001):
    s = signal()
    features = list(s.features)
    features[v.FLOW], features[v.MID] = flow, minute
    return replace(s, features=tuple(features))


class Entry(unittest.TestCase):
    def test_confirmation_boundaries(self):
        self.assertTrue(v.confirmed(short()))
        self.assertTrue(v.confirmed(short(1)))
        self.assertFalse(v.confirmed(short(0.199999)))
        self.assertFalse(v.confirmed(short(1, 0)))
        self.assertFalse(v.confirmed(short(0.8, -0.01)))
        for bad in (
            short(1.01),
            short(-1),
            short(float("nan")),
            short(minute=float("inf")),
            replace(short(), side=1),
        ):
            with self.assertRaises(ValueError):
                v.confirmed(bad)

    def test_switches_only_selected_rule(self):
        from types import SimpleNamespace

        events = [SimpleNamespace(s=short()), SimpleNamespace(s=short(0.19))]
        with patch.object(v.r, "one", return_value={}) as one, patch.object(v.audit, "verify_panel"):
            v.compare(events, 0, 86400)
        self.assertEqual(
            [(a.args[0], a.args[3]) for a in one.call_args_list],
            [(events, "v11"), (events, "fixed60"), (events[:1], "v11"), (events[:1], "fixed60")],
        )

    def test_keep_funding_priority(self):
        x = position("fixed60", calendar=3600)
        self.assertIsNone(advance(x, 1800, 100.1))
        self.assertIsNone(advance(x, 3539, 100.1))
        self.assertEqual(advance(x, 3540, 100.1)[1], "资金费前退出")
        self.assertFalse(x.checked)

    def test_cost_aware_review_and_stop(self):
        self.assertIs(v.r.policy.Engine("fixed60").sizing, v6_policy.sizing)
        self.assertEqual(position("fixed60").stop, position("v11").stop)
        self.assertEqual(advance(position("fixed60"), 3600, 102.1)[1], "止损")
        self.assertEqual(advance(position("fixed60"), 3600, 99.99)[1], v.r.policy.CHECKEXIT)
        self.assertIsNone(advance(position("fixed60"), 3600, 99.8))
        self.assertEqual(advance(position("fixed60"), 3600, 99.8, 2)[1], v.r.policy.CHECKEXIT)
        self.assertEqual(advance(position("fixed60"), 3600, 99.9, force="风险暂停")[1], "风险暂停")


class Evidence(unittest.TestCase):
    def test_independent_calendar(self):
        self.assertEqual(v.WEEKS[0][0], v.START)
        self.assertEqual(v.WEEKS[2][1], v.END)
        self.assertEqual(v.END - v.START, 21 * v.DAY)
        self.assertLess(v.END, v.r.START)
        self.assertEqual(v.WEEKS[1][0], v.WEEKS[0][1])
        self.assertEqual(v.WEEKS[2][0], v.WEEKS[1][1])

    def test_no_fills_fails_closed(self):
        m = dict(
            net=0,
            stress_net=0,
            flags={},
            stress_flags={},
            triple_flags={},
            drawdown=0,
            stress_dd=0,
            triple_dd=0,
        )
        results = {k: dict(metrics=m, records=[], weeks=[m] * 3) for k in v.CASES}
        self.assertEqual(len(v.test_issues(results)), 10)
        m["stress_flags"] = {"gap": 1}
        self.assertIn("Risk or data integrity check failed", v.test_issues(results))

    def test_corrupt_volume_is_rejected(self):
        raw = np.zeros((v.DAY, 2))
        bars = {
            "BTC": [None] * (6 * 288) + [(t, 0, 0, 0, 0, 0) for t in range(v.START, v.START + v.DAY, 300)]
        }
        with patch.object(inputs.np, "load", return_value=raw):
            flows = [("BTC", v.START, "trade")]
            self.assertEqual(inputs.verify_volumes(bars, flows), 192)
            raw[-1, 1] = 1
            with self.assertRaisesRegex(ValueError, "volume mismatch"):
                inputs.verify_volumes(bars, flows)
            raw[-1, 1] = -1
            with self.assertRaisesRegex(ValueError, "bad flow"):
                inputs.verify_volumes(bars, flows)


class DevelopmentCache(unittest.TestCase):
    def test_reject_holdout(self):
        from . import v15_fast as f

        with self.assertRaises(ValueError):
            f.work((v.START, v.END))
        with self.assertRaises(ValueError):
            f.key(v.WEEKS[0], "v11", "a", [])

    def test_fingerprint_includes_selected_entries_exit_and_source(self):
        from . import v15_fast as f
        from types import SimpleNamespace

        period = v.r.PERIODS[0]
        e = SimpleNamespace(s=replace(short(), at=period[0]))
        with patch.object(v.r, "identity", return_value={"engine": "test"}):
            base = f.key(period, "v11", "a", [e])
            self.assertNotEqual(base, f.key(period, "v11", "b", [e]))
            self.assertNotEqual(base, f.key(period, "fixed60", "a", [e]))
            self.assertNotEqual(base, f.key(period, "v11", "a", []))
            with self.assertRaises(ValueError):
                f.key(period, "v11", "a", [e, e])
            with self.assertRaises(ValueError):
                f.key(v.r.PERIODS[1], "v11", "a", [e])


class Attribution(unittest.TestCase):
    def test_exit_requires_same_entry(self):
        from . import v15_report as report

        t = dict(
            symbol="BTC",
            signal=0,
            at=12,
            entry=100,
            closed=1800,
            reason=v.r.policy.CHECKEXIT,
            net=-1.5,
            qty=1,
        )
        data = {k: [dict(records=[dict(t)])] for k in v.CASES}
        new = data["fixed60"][0]["records"][0]
        new.update(closed=3540, net=1, reason="资金费前退出")
        (pair,) = report.checkpoints("unit", data)
        self.assertEqual(pair["delta"], 2.5)
        self.assertEqual(pair["minutes60"], 59)
        new["at"] = 13
        with self.assertRaises(ValueError):
            report.checkpoints("unit", data)


class Matching(unittest.TestCase):
    def test_touch_is_not_a_fill_and_stress_rematches(self):
        from . import v15_execution as x
        from .v4_replay import Event

        quotes = np.zeros((41, 7))
        quotes[:, 0] = np.arange(41) * 1000 + 999
        quotes[:, 1:] = [99.99, 100, 10, 10, 50, 50]
        e = Event(short(), {"tickSz": 0.01}, quotes, 11, {}, {}, 28800)
        self.assertEqual(x.classify(e, 1), "never_reached")
        quotes[-1, 1:3] = [100, 100.01]
        self.assertEqual(x.classify(e, 1), "insufficient_cross")
        quotes[-1, 1:3] = [100.025, 100.035]
        self.assertEqual(x.classify(e, 1), "crossed")
        self.assertEqual(x.classify(e, 2), "insufficient_cross")
        quotes[-2, 0] = 0
        self.assertEqual(x.classify(e, 1), "quote_gap")
