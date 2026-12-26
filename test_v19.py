import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from . import v19_policy as policy, v19_replay as sim
from .test_v14 import signal


def aligned():
    s = signal()
    f = list(s.features)
    for k in ("efficiency", "efficiency_1h", "btc_1h"):
        f[policy.FEATURES.index(k)] = 0.01
    return replace(s, features=tuple(f))


class TestV19(unittest.TestCase):
    def test_trend_is_directional(self):
        s = aligned()
        self.assertTrue(policy.accepts(s, [10999, 100, 100.01], 11, 0.01))
        for k in ("efficiency", "efficiency_1h", "btc_1h"):
            f = list(s.features)
            f[policy.FEATURES.index(k)] = 0.0
            self.assertFalse(policy.accepts(replace(s, features=f), [10999, 100, 100.01], 11, 0.01))

    def test_both_cost_checks(self):
        s = aligned()
        q = [10999, 100, 100.01]
        f = list(s.features)
        f[policy.COST] = 0.251
        self.assertFalse(policy.accepts(replace(s, features=f), q, 11, 0.01))
        self.assertFalse(policy.accepts(s, [10999, 100, 101], 11, 0.01))

    def test_no_stale_or_future_quote(self):
        for stamp in (6000, 11000, 11001):
            with self.assertRaises(ValueError):
                policy.accepts(aligned(), [stamp, 100, 100.01], 11, 0.01)

    def test_no_post_submission_data(self):
        class Quotes:
            def __getitem__(self, i):
                if i != 10:
                    raise AssertionError("non-submission quote")
                return [10999, 100, 100.01]

        event = SimpleNamespace(s=aligned(), quotes=Quotes(), lag=11, spec={"tickSz": 0.01})
        rows = sim.select({"v11": [], "raw": [event]}, {("BTC", 0): 0.0})
        self.assertEqual(rows["v16"], [])
        self.assertEqual(rows["v19"], [event])

    def test_margin_never_relaxed(self):
        with patch.object(sim, "sizing", return_value=(1, 10, 0.005, 2.2)), patch.dict(
            sim.paper.PAPER_TIERS, BTC=(8, 0.01)
        ):
            self.assertEqual(sim.size(aligned(), 100, {}, 1, 1000, 1000, 0), (1, 8, 0.01, 2.2))
            self.assertIsNone(sim.size(aligned(), 100, {}, 1, 1000, 11, 0))

    def test_embargo_and_partition(self):
        self.assertGreater(sim.TEST[0] - sim.data.d.TAIL, 14400)
        for pair in (sim.DEV, sim.TEST):
            spans = sim.blocks(pair)
            self.assertEqual(len(spans), 3)
            self.assertEqual(spans[0][0], pair[0])
            self.assertEqual(spans[-1][1], pair[1])
            for (_, right), (left, _) in zip(spans, spans[1:]):
                self.assertEqual(right, left)
                e = SimpleNamespace(s=SimpleNamespace(at=left - 14400), calendar=left + 28800)
                self.assertEqual(sim.v.r.partition([e], pair[0], left, 240), [])

    def test_empty_and_corrupt_evidence(self):
        rows = {}
        for k in ("v11", "v16", "v19"):
            rows[k] = dict(
                full=sim.one([], {}, *sim.TEST, k),
                blocks=[sim.one([], {}, *span, k) for span in sim.blocks(sim.TEST)],
            )
        self.assertIn("Under 300 out-of-sample fills", sim.issues(rows, sim.TEST))
        rows["v19"]["full"]["metrics"]["triple_flags"] = {"possible_liquidation": 1}
        self.assertIn("Risk or data failure", sim.issues(rows, sim.TEST))

    def test_checkpoint_denominator(self):
        records = [dict(reason=sim.CHECKEXIT, net=-1), dict(reason="timeout", net=2)]
        self.assertEqual(sim.checkpoint(records)["per_entry"], -0.5)
        self.assertIsNone(sim.checkpoint([])["per_entry"])

    def test_batch_counts_and_concentration(self):
        a, b = sim.TEST
        ts = [
            dict(at=a + 11, signal=a, symbol=s, net=n, closed=a + 500)
            for s, n in (("BTC", 3), ("SOL", -1))
        ]
        stats = sim.robustness(ts, sim.TEST)
        self.assertEqual(stats["batches"], 1)
        self.assertEqual(stats["without_best_symbol"], -1)
        self.assertLessEqual(stats["lower"], 0)
        with self.assertRaises(ValueError):
            sim.robustness([dict(ts[0], closed=b)], sim.TEST)
