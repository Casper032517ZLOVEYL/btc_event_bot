import unittest
from types import SimpleNamespace
from unittest.mock import patch

from . import v12_replay as replay, v12_events as ev, v12_policy as policy
from .v9_policy import closed


def bars():
    return [[300 * i, 100, 101, 99, 100, 10] for i in range(15)]


def mirror(rows):
    return [(t, 200 - o, 200 - l, 200 - h, 200 - c, v) for t, o, h, l, c, v in rows]


class Signals(unittest.TestCase):
    def test_plan(self):
        replay.verify()
        self.assertEqual(len(policy.NAMES), 6)
        self.assertNotIn(policy.CONTROL, policy.NAMES)
        for (_, end), (start, _) in zip(replay.SECTIONS, replay.SECTIONS[1:]):
            self.assertEqual(end, start)
        self.assertEqual(replay.SECTIONS[-1][1], ev.TAIL)
        self.assertEqual(ev.STOP - ev.TAIL, 16 * 3600)

    def test_relay(self):
        b = bars()
        b[-1][2] = b[-1][4] = 102
        self.assertIn("relay-long", policy.routes(b, 1, []))
        self.assertIn("relay-short", policy.routes(mirror(b), -1, []))
        self.assertEqual(policy.routes(b, -1, []), {})
        b[-1][0] += 300
        self.assertEqual(policy.routes(b, 1, []), {})

    def test_sweep(self):
        b = bars()
        b[-1][3:5] = [98, 100.5]
        self.assertIn("sweep-long", policy.routes(b, 0, []))
        self.assertIn("sweep-short", policy.routes(mirror(b), 0, []))
        b[-1][2] = 102
        self.assertEqual(policy.routes(b, 0, []), {})
        b[-1][4] = 101
        self.assertEqual(policy.routes(b, 0, []), {})

    def test_breadth(self):
        b = bars()
        b[-2][4] = 99
        b[-1][4] = b[-1][2] = 102
        for count in (7, 8):
            peers = [0.01] * count + [-0.01] * (11 - count)
            self.assertEqual("breadth-long" in policy.routes(b, 0, peers), count == 8)
            self.assertEqual(
                "breadth-short" in policy.routes(mirror(b), 0, [-r for r in peers]), count == 8
            )
        self.assertFalse(policy.routes(b, 0, [0.01] * 10))
        self.assertFalse(policy.routes(b, 0, [0.03] * 11))

    def test_known_at_boundary(self):
        t = 6 * 86400 + 900
        data = {
            s: [[i, 100, 101, 99, 100 if i < t else 777, 1] for i in range(0, t + 3600, 300)]
            for s in ev.COINS
        }
        hours = [[i] for i in range(0, t + 3600, 3600)]
        clock = SimpleNamespace(bars={"BTC": hours})
        with patch.object(policy, "proposals", return_value={}) as f:
            ev.contexts(data, clock, "BTC", t // 300, 0.1, policy.NAMES)
        _, past, _, peers, h = f.call_args.args
        for p in [past, *peers.values()]:
            self.assertEqual(p[-1][0], t - 300)
            self.assertEqual(max(row[4] for row in p), 100)
        self.assertEqual(closed(h, t // 3600 * 3600, 3600)[-1][0], t - 900 - 3600)
        self.assertIsNone(closed(h, t, 3600))

    def test_no_single_window_edge(self):
        good = lambda x: replay.gross_ok([dict(gross=n) for n in x])
        self.assertFalse(good([100, 2, -2]))
        self.assertTrue(good([100, 2, -1]))
        self.assertFalse(good([1, 1]))
        self.assertFalse(good([1, 2, float("nan")]))

    def test_gross_before_cost_ranking(self):
        def span(v):
            return dict(
                gross=v,
                net=v - 0.1,
                stress_net=v - 0.2,
                trades=19,
                clusters=14,
                flags={},
                stress_flags={},
                drawdown=0,
                stress_dd=0,
            )

        hist = {name: [span(v) for v in (100, 1, -5)] for name in policy.NAMES}
        self.assertIsNone(replay.choose(hist, False))
        hist["relay-short"] = [span(1)] * 3
        self.assertEqual(replay.choose(hist, False), "relay-short")
        self.assertIsNone(replay.choose(hist, True))
        hist["relay-short"][0]["trades"] = 20
        self.assertEqual(replay.choose(hist, True), "relay-short")
        hist["relay-short"][0]["stress_flags"] = {"bad": 1}
        self.assertIsNone(replay.choose(hist, True))

    def test_incomplete(self):
        with self.assertRaises(ValueError):
            ev.check({"BTC": bars()}, 0, 86400)
        self.assertEqual(replay.daily_test([]), 1)


class Evidence(unittest.TestCase):
    def test_reject_stale_experiment(self):
        from . import v12_report as report

        with self.assertRaisesRegex(ValueError, "Freeze mismatch"):
            report.evidence(dict(chosen="relay-short", plan=replay.PLAN, source="invalid"), {}, {})

    def test_reconcile_costs(self):
        from . import v12_report as report

        m = dict(
            start=0,
            end=30,
            trades=1,
            signals=1,
            wins=1,
            gross=2,
            net=1,
            stress_net=0,
            drawdown=0,
            stress_dd=0,
            mark30=0,
            fees=0.5,
            spread=0.25,
            limit_delta=0,
            slippage=0.25,
            flags={},
            clusters=1,
            skips={},
        )
        t = dict(
            symbol="BTC",
            at=1,
            closed=29,
            qty=1,
            side=1,
            gross=2,
            net=1,
            fees=0.5,
            spread=0.25,
            limit_delta=0,
            slippage=0.25,
        )
        report.check_span(m, 0, 30, [t])
        for invalid in (dict(t, closed=30), dict(t, gross=3), dict(t, fees=float("nan"))):
            with self.assertRaises(ValueError):
                report.check_span(m, 0, 30, [invalid])
        with self.assertRaises(ValueError):
            report.check_span(dict(m, net=float("inf")), 0, 30, [t])
        with self.assertRaises(ValueError):
            report.check_span(m, 0, 30, [])

    def test_zero_fills_have_no_rate(self):
        from . import v12_report as report
        from collections import defaultdict

        self.assertIsNone(report.summary([defaultdict(int)])["rate"])

    def test_zero_loss_uses_no_infinite_pf(self):
        from .v12_report import performance

        self.assertIn("盈利因子 —", performance([dict(net=1)]))
        self.assertIn("盈利因子 0.50", performance([dict(net=-2), dict(net=1)]))
