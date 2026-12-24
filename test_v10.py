import unittest
from types import SimpleNamespace
from unittest.mock import patch
from dataclasses import replace
from . import v10_policy as p
from .test_v4_batch import S, SPEC
from .test_v9 import bars

try:
    import numpy as np
    from . import v10_replay as study, v4_replay
except ModuleNotFoundError as exc:
    if exc.name not in ("numpy", "sklearn", "lightgbm"):
        raise
    study = None


def signal(side, sym="BTC", **kw):
    f = list(S.features)
    f[:2] = [1, side]
    for k, v in kw.items():
        f[p.base.FEATURES.index(k)] = v
    return replace(S, at=0, symbol=sym, side=side, features=tuple(f))


class PolicyTests(unittest.TestCase):
    def test_confirmation_no_chasing(self):
        b = bars(3)
        b[-1][4] = 100.5
        self.assertTrue(p.recross(b, 1, 100, 1))
        b[-1][4] = 100.51
        self.assertFalse(p.recross(b, 1, 100, 1))
        b[-1][4] = 99.6
        self.assertTrue(p.recross(b, -1, 100, 1))
        b[-2][4] = 99.8
        self.assertFalse(p.recross(b, -1, 100, 1))

    def test_current_hour_is_excluded_until_close(self):
        b = bars(145 * 12)
        b[-1][2] = 123
        c = p.Clock({"BTC": b})
        with patch.object(p, "trend", return_value=None) as trend:
            c.context("BTC", b[-145:-1], 0.01, {}, [])
            self.assertEqual(trend.call_args.args[0][-1][2], 101)
            c.context("BTC", b[-144:], 0.01, {}, [])
            self.assertEqual(trend.call_args.args[0][-1][2], 123)

    def test_signed_market(self):
        self.assertTrue(p.asymmetric(signal(1, excess_1h=1, breadth_1h=1)))
        self.assertFalse(p.asymmetric(signal(1, excess_1h=1, breadth_1h=0)))
        self.assertFalse(p.asymmetric(signal(-1, excess_1h=1, btc_1h=-0.5)))
        self.assertTrue(p.asymmetric(signal(-1, "MU", excess_1h=1, btc_1h=-0.5, median_1h=0.1)))
        self.assertFalse(p.asymmetric(signal(-1, excess_1h=float("nan"))))

    def position(self, calendar=28800):
        e = SimpleNamespace(s=signal(1), spec=SPEC, calendar=calendar)
        return p.open_position(e, "dynamic", 100, 1)

    def test_profit_gates(self):
        a = self.position()
        self.assertEqual(a.advance(1800, *[100.01] * 4)[1], "延长前净收益不足")
        a = self.position()
        self.assertIsNone(a.advance(1800, *[100.5] * 4))
        self.assertEqual(a.advance(14400, *[100.5] * 4)[1], "四小时盈利或趋势不足")
        a = self.position()
        self.assertIsNone(a.advance(1800, *[100.5] * 4))
        self.assertIsNone(a.advance(14340, *[100.6] * 4))
        self.assertIsNone(a.advance(14400, *[100.7] * 4))
        self.assertEqual(a.advance(21600, *[100.7] * 4)[1], "持仓超时")

    def test_exit_priority(self):
        a = self.position(7200)
        self.assertEqual(a.timeout, 7140)
        self.assertEqual(a.advance(7140, *[100.5] * 4)[1], "资金费前退出")
        a = self.position()
        self.assertEqual(a.advance(14400, *[98.0] * 4)[1], "止损")
        self.assertEqual(self.position().advance(14400, *[101.0] * 4, force="风险暂停")[1], "风险暂停")
        self.assertIs(p.sizing, p.base.sizing)


@unittest.skipIf(study is None, "Requires research dependencies")
class ArchiveTests(unittest.TestCase):
    def test_utc8_trade_file_partial_boundary(self):
        book = np.zeros((86400, 7))
        vol = np.ones((86400, 2))
        history = [[0] * 5 + [600]] * (144 + 192)
        with patch.object(np, "load", side_effect=[book, vol]) as load:
            q, v, _ = v4_replay.days("BTC", 0, 57600, history)
            self.assertEqual((len(q), len(v), load.call_count), (57600, 57600, 2))
        with patch.object(np, "load", side_effect=[book, vol, vol]):
            q, v, _ = v4_replay.days("BTC", 0, 57900, history + [[0] * 5 + [600]])
            self.assertEqual((len(q), len(v)), (57900, 57900))
        with patch.object(np, "load", side_effect=[book, vol[:-1]]):
            with self.assertRaises(ValueError):
                v4_replay.days("BTC", 0, 57600, history)

    def test_no_duplicate_per_hour(self):
        events = [SimpleNamespace(s=replace(S, at=t)) for t in (300, 0, 3600)]
        self.assertEqual([r.s.at for r in study.unique(events)], [0, 3600])

    def test_no_substitution(self):
        study.verify()
        self.assertEqual(study.SECTIONS["bridge"][1], study.SECTIONS["check"][0])
        self.assertFalse(study.complete({}, study.CHECK, study.CUTOFF))
        audit = {k: dict(seconds=57600, matched_bars=192, stale_with_trades=0) for k in study.SYMS}
        self.assertTrue(study.complete(audit, study.CHECK, study.CUTOFF))
        audit["BTC"]["stale_with_trades"] = 1
        self.assertFalse(study.complete(audit, study.CHECK, study.CUTOFF))
