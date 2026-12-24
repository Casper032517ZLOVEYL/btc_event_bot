import unittest
from dataclasses import replace
from types import SimpleNamespace
from .v4_policy import Limits, Runner, sizing, posterior, FEATURES
from .v3_policy import Signal

try:
    from . import v4_batch as batch
    from .v4_replay import Event, order, simulate, potential_liquidation
    import numpy as np
except ModuleNotFoundError as exc:
    if exc.name not in ("numpy", "sklearn", "lightgbm"):
        raise
    batch = None

SPEC = dict(ctVal=1, lotSz=0.01, minSz=0.01, tickSz=0.01)
S = Signal(86400, "MU", 1, 1, 100, (0.0,) * (len(FEATURES) - 1) + (50.0,))


class GuardTests(unittest.TestCase):
    def test_limits(self):
        l = Limits()
        l.observe(86400, 1000.0)
        l.close(86401, S, -1.0)
        self.assertFalse(l.allowed(86405, S, []))
        self.assertTrue(l.allowed(86405, replace(S, side=-1), []))
        self.assertTrue(l.allowed(87301, S, []))
        l.observe(87400, 979.0)
        self.assertFalse(l.allowed(87401, S, []))
        l.observe(172800, 979.0)
        self.assertTrue(l.allowed(172801, S, []))
        l.observe(172802, 919.0)
        l.observe(259200, 999.0)
        self.assertFalse(l.allowed(259201, S, []))

    def test_position_caps(self):
        l = Limits()
        self.assertFalse(
            l.allowed(90000, S, [SimpleNamespace(signal=replace(S, symbol=k)) for k in ("BTC", "ETH")])
        )
        self.assertFalse(
            l.allowed(
                90000, S, [SimpleNamespace(signal=replace(S, side=-1, symbol=str(k))) for k in range(5)]
            )
        )
        for i in range(3):
            l.close(87000 + i, replace(S, symbol="ETH"), -1.0)
        self.assertFalse(l.allowed(88000, S, []))

    def test_size(self):
        qty, lev, _, unit = sizing(S, 100, SPEC, 50, 1000, 1000, 0)
        self.assertLessEqual(qty * unit, 2.5)
        self.assertLessEqual(lev, 5)
        self.assertIsNone(sizing(S, 100, SPEC, 50, 1000, 1000, 15))
        self.assertIsNone(sizing(replace(S, symbol="BTC"), 100, SPEC, 50, 1000, 1000, 0))

    def test_runner_both_sides(self):
        for d in (1, -1):
            p = Runner.open(replace(S, side=d), 100, 2, SPEC, "runner")
            for i, gain in enumerate((0.5, 0.8, 1.4, 1.6, 2.2), 1):
                stop = p.stop
                self.assertIsNone(p.advance(S.at + i, *([100 + d * gain] * 4)))
                self.assertGreaterEqual((p.stop - stop) * d, 0.0)
                self.assertEqual(p.left, 1 if gain >= 1.5 else 2)
            result = p.advance(S.at + 12, *([100] * 4))
            self.assertEqual(result[1], "移动保护")
            self.assertEqual(p.left, 0.0)

    def test_forward_filter(self):
        bars = [[i, 100 + i, 102 + i, 100 + i, 101 + i, 2] for i in range(144)]
        p = posterior(bars)
        self.assertAlmostEqual(sum(p), 1)
        self.assertGreater(p[0], p[1])


@unittest.skipUnless(batch, "requires research packages")
class BatchTests(unittest.TestCase):
    def example(self):
        q = np.array([[(S.at + i) * 1000 - 1, 99.99, 100.01, 50, 50, 100, 100] for i in range(1, 1816)])
        marks = {t: (99.0, 101.0) for t in range(S.at, S.at + 2100, 300)}
        return Event(S, SPEC, q, 11, {}, marks, S.at + 28800)

    def test_limit_requires_trade_through(self):
        e = self.example()
        e.quotes[11, 1:3] = (99.98, 99.99)
        self.assertIsNone(order(e, "limit", 1))
        e.quotes[13, 1:3] = (99.89, 99.91)
        self.assertEqual(order(e, "limit", 1)[:2], (S.at + 14, 99.99))
        e.quotes[12, 0] = 0
        self.assertIsNone(order(e, "limit", 1))

    def test_liquidation_uncertainty(self):
        e = self.example()
        self.assertFalse(potential_liquidation(e, 100, 5, 0.03, S.at, S.at + 450))
        e.marks[S.at] = (74, 102)
        self.assertTrue(potential_liquidation(e, 100, 5, 0.03, S.at, S.at + 450))
        e.marks.clear()
        self.assertIsNone(potential_liquidation(e, 100, 5, 0.03, S.at, S.at + 450))

    def test_gap_and_funding(self):
        e = self.example()
        e.quotes[40, 0] = 0
        m, r = simulate([(1.0, e)], "market", "runner", 1)
        self.assertEqual(m["flags"]["gap"], 1)
        self.assertEqual(len(r), 1)
        self.assertLess(m["net"], 0)
        e.calendar = S.at + 1800
        self.assertIsNone(order(e, "market", 1))

    def test_no_approval_without_thresholds(self):
        m = dict(
            pf=1.5,
            trades=300,
            net=3,
            stress_net=1,
            stress_trades=280,
            flags={},
            stress_flags={},
            drawdown=0.05,
            stress_dd=0.06,
            win_rate=0.5,
            payoff=1.5,
            avg_net=0.01,
        )
        self.assertTrue(batch.target(m))
        for field, v in dict(
            pf=1.3,
            trades=299,
            flags={"gap": 1},
            stress_net=0,
            drawdown=0.08,
            win_rate=0.49,
            payoff=1.49,
            stress_flags={"possible_liquidation": 1},
        ).items():
            self.assertFalse(batch.target(dict(m, **{field: v})))
        self.assertEqual(len(batch.VARIANTS), 24)


class ApprovalTests(unittest.TestCase):
    def test_incomplete_bundle_rejected_without_ledger(self):
        import tempfile
        from pathlib import Path
        from .v4_release import stage
        from .v3_live import approved_trial

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "btc-index.sqlite3"
            for bundle in (
                {"model": {"version": 4}},
                {"model": {"version": 4}, "history": {"historical_passed": True}},
            ):
                self.assertFalse(stage(path, bundle))
                with self.assertRaises(ValueError):
                    approved_trial(path, bundle)
            self.assertFalse(list(Path(folder).iterdir()))

    def test_v4_runtime_ledger(self):
        from .v3_live import V3Paper
        from contextlib import closing
        from unittest.mock import patch
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder, patch(
            "btc_event_bot.v4_live.forecast", return_value={"allowed": True, "expected": 0.5}
        ):
            p = V3Paper(
                Path(folder) / "test.sqlite3", dict(version=4, mode="runner", execution="market"), now=S.at
            )
            row = dict(
                symbol="MU",
                tick=0.01,
                contract=1.0,
                minimum=0.01,
                lot=0.01,
                flow=0.8,
                mark=100,
                warm=True,
                funding_at=S.at + 8000,
                funding_rate=0.0,
                v3=S,
                bid=99.99,
                ask=100.01,
                bid_size=10.0,
                ask_size=10.0,
                expires_at=S.at + 30,
            )
            with closing(p.connect()) as db:
                for dt in (10, 11, 12):
                    p.step(db, [dict(row, at=S.at + dt)], S.at + dt)
                self.assertEqual(len(p.state()["positions"]), 1)
                self.assertEqual(p.state()["principal"], 1000)
                p.step(db, [dict(row, at=S.at + 13, bid=98, mark=98)], S.at + 13)
                self.assertFalse(p.state()["positions"])
                self.assertLess(p.state()["balance"], 1000)

    def test_blind_window_is_in_future(self):
        if not batch:
            self.skipTest("Requires research libraries")
        from .v4_blind import run
        from .v4_frozen import identity
        import json, time, tempfile
        from unittest.mock import patch
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder, patch("btc_event_bot.v4_blind.OUT", Path(folder)):
            m = {"version": 4}
            key = identity(m)
            (Path(folder) / ("OKX-V4-frozen-" + key + ".json")).write_text(json.dumps(m))
            t = int(time.time())
            r = run(dict(historical_passed=True, preview=False, plan=batch.PLAN, model_id=key, frozen_at=t))
            self.assertGreater(r["start"], t)
            self.assertEqual(r["end"] - r["start"], 3 * 86400)
            self.assertGreater(r["check_after"], r["end"])

    def test_approval_requires_real_matching_windows_and_frozen_model(self):
        from .v4_release import approved, PLAN, END, DAY, SYMBOLS
        from .v4_frozen import identity
        from unittest.mock import patch

        m = dict(
            version=4,
            features=list(FEATURES),
            models={"coin": {"weights": [1]}},
            execution="market",
            mode="runner",
            family="linear",
            state="rule",
            plan=PLAN,
            cutoff=END - 9 * DAY,
        )
        key = identity(m)
        perf = dict(
            pf=1.55,
            win_rate=0.55,
            trades=300,
            wins=165,
            net=12.0,
            avg_net=0.04,
            payoff=1.6,
            flags={},
            stress_flags={},
            stress_trades=285,
            stress_net=5.0,
            drawdown=0.04,
            stress_dd=0.06,
        )

        def audit(n):
            return {s: dict(matched_bars=288 * n, stale_with_trades=0) for s in SYMBOLS.values()}

        h = dict(
            model_id=key,
            plan=PLAN,
            preview=False,
            historical_passed=True,
            development={"choice": "market-runner-rule-linear"},
            frozen_at=END + 300,
            overall=perf,
            windows=[
                dict(start=END - n * DAY, end=END - (n - 3) * DAY, fixed=perf, expanding=perf)
                for n in (9, 6, 3)
            ],
            audit=audit(19),
            test_audit=audit(9),
        )
        b = dict(
            model_id=key,
            start=END + DAY,
            end=END + 4 * DAY,
            source_conflicts=0,
            audit=audit(3),
            metrics=perf,
        )
        bundle = dict(history=h, blind=b, model=m, model_id=key)
        with patch("btc_event_bot.v4_release.time.time", return_value=END + 6 * DAY):
            self.assertTrue(approved(bundle))
            self.assertFalse(approved(dict(bundle, blind=dict(b, start=END))))
            self.assertFalse(approved(dict(bundle, model=dict(m, mode="split"))))
            self.assertFalse(approved(dict(bundle, blind=dict(b, source_conflicts=1))))
            self.assertFalse(approved(dict(bundle, history=dict(h, windows=h["windows"][1:]))))


@unittest.skipUnless(batch, "requires research packages")
class ArchiveTests(unittest.TestCase):
    def test_provisional_range_requires_confirmed_enclosing_bar(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from . import v4_marks as marks

        with tempfile.TemporaryDirectory() as folder, patch.object(
            marks, "CACHE", Path(folder)
        ), patch.object(marks, "request") as request:
            for lo, closed in [("91", "0"), ("96", "1")]:
                request.return_value = [["900000", "100", "103", lo, "101", closed]]
                with self.assertRaises(ValueError):
                    marks.wider_range("SOXL", 1200, 95, 102, True)
                self.assertFalse(list(Path(folder).iterdir()))
            request.return_value = [["900000", "100", "103", "91", "101", "1"]]
            self.assertEqual(marks.wider_range("SOXL", 1200, 95, 102, True), (91, 103))
            self.assertEqual(marks.wider_range("SOXL", 1200, 95, 102, False), (91, 103))
            self.assertEqual(request.call_count, 3)

    def test_frozen_window_is_not_reselected(self):
        import tempfile, json
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as folder, patch.object(
            batch, "OUT", Path(folder)
        ), patch.object(batch, "generate") as generate, patch.object(batch, "finish") as finish:
            report = dict(
                universe=list(batch.SYMS),
                preview=False,
                plan=batch.PLAN,
                frozen_at=1799000000,
                stage="needs_fresh_blind_test",
            )
            path = Path(folder) / "OKX-V4-batch.json"
            path.write_text(json.dumps(report))
            batch.run(execute=True)
            generate.assert_not_called()
            finish.assert_called_once_with(report, path, True)
