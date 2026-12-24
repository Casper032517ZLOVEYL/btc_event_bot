import unittest
from dataclasses import replace
from types import SimpleNamespace
from . import v9_policy as p
from .test_v4_batch import S
from .v8_policy import context
from .v6_policy import ProtectedRunner
from .test_v4_batch import SPEC

try:
    from . import v9_replay as research
except ModuleNotFoundError as exc:
    if exc.name not in ("numpy", "sklearn", "lightgbm"):
        raise
    research = None


def bars(n):
    return [[i * 300, 100.0, 101.0, 99.0, 100.0, 1.0] for i in range(n)]


class TestClocks(unittest.TestCase):
    def test_aggregate_boundaries_only(self):
        b = bars(8)
        b[3][1] = 99.5
        b[4][2] = 104.0
        b[5][3:] = [97.0, 100.5, 9.0]
        self.assertEqual(p.aggregate(b[1:], 15), [(900, 99.5, 104.0, 97.0, 100.5, 11.0)])
        with self.assertRaises(ValueError):
            p.aggregate(b[:2] + b[3:], 15)
        with self.assertRaises(ValueError):
            p.aggregate(b, 10)

    def test_future_price_cannot_change_closed_context(self):
        for minute in p.HOLDS:
            step = minute // 5
            rows = bars(145 * step)
            stop = 144 * minute * 60
            a = p.aggregate(rows, minute)
            rows[-1][2] = 999
            b = p.aggregate(rows, minute)
            self.assertEqual(p.closed(a, stop, minute * 60), p.closed(b, stop, minute * 60))
            self.assertEqual(len(p.closed(a, stop, minute * 60)), 144)
            self.assertIsNone(p.closed(a, stop - 1, minute * 60))
            self.assertIsNone(p.closed(a, stop - minute * 60, minute * 60))

    def test_four_hour_signal_uses_aggregate_and_keeps_flow_units(self):
        from unittest.mock import patch

        rows = bars(144 * 48)
        for r in rows:
            r[2:4] = [100.2, 99.8]
        rows[-1][2] = 100.4
        rows[-1][4] = 100.35
        c = p.Clock(240, {"BTC": rows})
        with patch.object(p.base, "from_context", return_value="signal") as factory:
            self.assertEqual(c.context("BTC", rows[-144:], 0.01, {}, rows[-13:]), "signal")
            ctx, tick, avg = factory.call_args.args
            self.assertEqual((ctx[0].at, ctx[7], avg), (144 * 14400, 1, 48))
            self.assertEqual(ctx[8], 0.002)

    def test_long_hold_checks_cost_and_funding(self):
        s = replace(S, at=0)
        pos = ProtectedRunner.create(s, 100, 1, SPEC, "hold240", 7200)
        self.assertEqual(pos.timeout, 7140)
        self.assertEqual(pos.advance(1800, 100, 100, 100, 100)[1], "延长前净收益不足")
        pos = ProtectedRunner.create(s, 100, 1, SPEC, "hold240", 7200)
        self.assertIsNone(pos.advance(1800, 100.5, 100.5, 100.5, 100.5))
        self.assertEqual(pos.advance(7140, 100.5, 100.5, 100.5, 100.5)[1], "资金费前退出")


@unittest.skipIf(research is None, "Requires research dependencies")
class TestReplay(unittest.TestCase):
    def test_purge_stops_at_funding(self):
        e = SimpleNamespace(s=replace(S, at=0), calendar=28800)
        self.assertEqual(research.partition([e], 0, 7200, 240), [])
        self.assertEqual(research.partition([e], 0, 7200, 30), [e])
        e.calendar = 7200
        self.assertEqual(research.partition([e], 0, 7200, 240), [e])
        self.assertEqual(research.v8.label_end(e, "hold240"), 7140)

    def test_no_overlap_for_extended_horizon(self):
        sample = lambda t: SimpleNamespace(
            s=replace(S, at=t), calendar=28800, outcomes={("market", "hold240"): (1, 0)}
        )
        rows = [sample(i) for i in (0, 1800, 3600, 14400)]
        keep = research.v8.independent(rows, "market", [0], "equity-long", "hold240")
        self.assertEqual([e.s.at for e in keep], [0, 14400])

    def test_baseline_drift_stops_comparison(self):
        with self.assertRaises(ValueError):
            research.verify_baseline({"x": {"windows": [dict(net=1)]}}, {"x": {"windows": [dict(net=-1)]}})
