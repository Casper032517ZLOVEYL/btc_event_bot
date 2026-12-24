import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
import numpy as np
from . import v14_policy as p, v14_replay as r, v14_cache as cache
from .v3_policy import Signal
from .v4_replay import Event


def signal(cost=0.1):
    f = [0.0] * len(p.FEATURES)
    f[0] = 1
    f[p.COST] = cost
    return Signal(0, "BTC", -1, 2, 100, tuple(f))


def position(case="combined", calendar=28800):
    e = SimpleNamespace(
        s=signal(), spec={"lotSz": 1, "ctVal": 1, "tickSz": 0.01, "minSz": 1}, calendar=calendar
    )
    return p.Engine(case).open_position(e, "hold240", 100, 4)


def advance(obj, sec, ask, mult=1, force=None):
    return obj.advance(sec, ask, ask, ask, ask, mult, force)


def grace():
    obj = position()
    advance(obj, 1500, 100.1)
    advance(obj, 1800, 99.95)
    assert obj.grace
    return obj


class Checkpoint(unittest.TestCase):
    def test_cost_gate_boundary_and_invalid(self):
        self.assertTrue(p.include(signal(0.25), "combined"))
        self.assertFalse(p.include(signal(0.251), "combined"))
        self.assertTrue(p.include(signal(0.251), "checkpoint"))
        for v in (-1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                p.include(signal(v), "entry")

    def test_exact_time_asks_required(self):
        for prior in (None, 99.90, 99.95):
            x = position()
            if prior is not None:
                advance(x, 1500, prior)
            self.assertEqual(advance(x, 1800, 99.95)[1], p.CHECKEXIT)
        x = position()
        advance(x, 1500, 100.1)
        self.assertEqual(advance(x, 1801, 99.95)[1], p.CHECKEXIT)

    def test_only_small_losses_and_current_costs(self):
        for px, mult in ((100.2, 1), (99.99, 2)):
            x = position()
            advance(x, 1500, 100.3, mult)
            self.assertEqual(advance(x, 1800, px, mult)[1], p.CHECKEXIT)
        x = position()
        self.assertIsNone(advance(x, 1800, 99.8))
        self.assertFalse(x.grace)

    def test_grace_ends_once(self):
        x = grace()
        self.assertIsNone(advance(x, 2699, 99.95))
        self.assertEqual(advance(x, 2700, 99.95)[1], p.CHECKEXIT)
        x = grace()
        self.assertIsNone(advance(x, 2700, 99.7))
        self.assertFalse(x.grace)
        self.assertIsNone(advance(x, 2800, 100.01))
        self.assertTrue(x.checked)

    def test_stop_and_pause_priority(self):
        self.assertEqual(advance(grace(), 1801, 102.1)[1], "止损")
        self.assertEqual(advance(grace(), 1801, 100.4)[1], "延长期间亏损超限")
        self.assertEqual(advance(grace(), 1801, 100.4, force="风险暂停")[1], "风险暂停")
        x = position(calendar=2160)
        advance(x, 1500, 100.2)
        advance(x, 1800, 99.95)
        self.assertEqual(advance(x, 2100, 100.4)[1], "资金费前退出")

    def test_trailing_and_no_widening(self):
        x = grace()
        old = x.stop
        self.assertIsNone(advance(x, 1860, 98.2))
        self.assertLess(x.stop, old)
        self.assertEqual(advance(x, 1861, x.stop + 0.01)[1], "移动保护")

    def test_fixed_clocks(self):
        for case, minute in (
            ("fixed15", 15),
            ("fixed45", 45),
            ("fixed60", 60),
            ("v11", 30),
            ("entry", 30),
        ):
            x = position(case)
            self.assertIsNone(advance(x, minute * 60 - 1, 100.2))
            self.assertEqual(advance(x, minute * 60, 100.2)[1], p.CHECKEXIT)


class ReplayTests(unittest.TestCase):
    def test_cached_quotes_read_only_and_corruption(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "x.npz"
            e = Event(signal(), {}, np.ones((20, 7)), 11, {}, {0: (99, 101)}, 28800)
            cache.save(path, [e], {}, "source")
            events, _ = cache.load(path, "source")
            self.assertEqual(events[0].s, e.s)
            self.assertEqual(events[0].marks[0], [99, 101])
            with self.assertRaises(ValueError):
                events[0].quotes[0, 1] = 1
            with self.assertRaises(ValueError):
                cache.load(path, "changed")
            path.write_bytes(path.read_bytes() + b"bad")
            with self.assertRaises(ValueError):
                cache.load(path, "source")

    def test_protect_holdout_and_frozen_outputs(self):
        self.assertLess(r.END, r.PERIODS[0][0])
        self.assertEqual(r.END - r.START, 28 * r.DAY)
        with self.assertRaises(ValueError):
            cache.panel(r.START, r.END - 1)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "x.json"
            r.write_once(path, {})
            with self.assertRaises(FileExistsError):
                r.write_once(path, {})

    def test_mismatch_rejected(self):
        with self.assertRaises(ValueError):
            r.baseline([dict(at=1)], [])
        with self.assertRaises(ValueError):
            r.baseline([dict(at=1)], [dict(at=2)])


class DevelopmentCache(unittest.TestCase):
    def test_reject_test_period(self):
        from . import v14_benchmark as b

        with self.assertRaises(ValueError):
            b.run((r.START, r.END, "v11"))

    def test_reject_tampering_and_stale_cache(self):
        from . import v14_benchmark as b

        with TemporaryDirectory() as folder:
            file = Path(folder) / "saved.json"
            self.assertIsNone(b.read_result(file, "abc"))
            file.write_text('{"result":{"net":12},"sha":"abc","key":"abc"}')
            with self.assertRaises(ValueError):
                b.read_result(file, "abc")
            with self.assertRaises(ValueError):
                b.read_result(file, "new-key")

    def test_fingerprint_sensitive_to_rule_and_data(self):
        from . import v14_benchmark as b

        a, end = r.PERIODS[0]
        key = b.fingerprint(a, end, "v11", "input-a")
        self.assertNotEqual(key, b.fingerprint(a, end, "entry", "input-a"))
        self.assertNotEqual(key, b.fingerprint(a, end, "v11", "input-b"))

    def test_holdout_screen_handles_zero_fills(self):
        def entry():
            m = dict(net=0, gross=0, stress_net=0, flags={}, stress_flags={}, drawdown=0, stress_dd=0)
            return dict(metrics=m, halves=[m, m], records=[])

        self.assertEqual(len(r.test_issues(dict(v11=entry(), combined=entry()))), 4)

    def test_audit_trade_keys(self):
        from . import v14_report as report

        row = dict(signal=0, symbol="BTC")
        with self.assertRaises(ValueError):
            report.index([dict(records=[row, row])])

    def test_matching_stops_use_preserved_risk_engine(self):
        from . import v6_policy as original

        self.assertIs(p.Engine("combined").sizing, original.sizing)
        self.assertIs(p.Engine("v11").sizing, original.sizing)
        self.assertEqual(position("combined").stop, position("v11").stop)
