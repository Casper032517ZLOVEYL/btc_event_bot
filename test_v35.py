import json
import unittest
import tempfile
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from .test_v3 import T, SPEC, row
from .test_v34 import fixture, bundle
from .v34_policy import confirm
from .v35_policy import AdaptivePosition, MODE, TARGET, PLAN, validated
from .v35_release import stage
from .v32_policy import model_id
from .v3_live import approved_trial, load_position, V3Paper, monitor_for
from .v34_live import FlowMonitor
from .v3_policy import adverse
from .swap_paper import FEE


def example(d=1, kind=0, qty=2):
    s = confirm(*fixture(), 70, 10)
    s = replace(s, side=d, distance=2.0, features=(kind,) + s.features[1:])
    return AdaptivePosition.open(s, 244.0, qty, SPEC)


def advance(p, t, price, mult=1, force=None):
    return p.advance(T + t, price, price, price, price, mult, force)


def approval():
    m, r = bundle()
    m.update(target=TARGET, mode=MODE, plan=PLAN)
    m["models"]["breakout"].update(mode=MODE, target=TARGET, choice="ridge-adaptive")
    r.update(plan=PLAN, model_id=model_id(m))
    return m, r


class ExitTests(unittest.TestCase):
    def test_direction_and_dynamic_limits(self):
        for d in (-1, 1):
            for kind, base in enumerate((2.25, 2.0, 1.5)):
                p = example(d, kind)
                self.assertAlmostEqual((p.target - p.entry) * d, base * 2)
                self.assertAlmostEqual((p.entry - p.stop) * d, 2.0)
                initial = p.target
                for t in range(12, 120):
                    self.assertIsNone(advance(p, t, p.entry))
                    self.assertEqual(p.target, initial)
                advance(p, 120, p.entry)
                self.assertLess((p.target - initial) * d, 0)
                self.assertLess((p.entry - p.stop) * d, 2)
                stop = p.stop
                for t in range(121, 181):
                    advance(p, t, p.entry + d * (1.3 if t % 2 else -0.6))
                    self.assertGreaterEqual((p.stop - stop) * d, 0)
                self.assertGreater(p.vol_ratio, 1)

    def test_no_data_gap_tightening(self):
        p = example()
        for t in (55, 58, 60, 62, 115, 118, 120):
            advance(p, t, p.entry)
        self.assertEqual(p.vol_ratio, 1.0)
        with self.assertRaises(ValueError):
            advance(p, 119, p.entry)

    def test_taker_cost_protection_and_gap(self):
        for d in (-1, 1):
            for mult in (1, 2):
                p = example(d)
                advance(p, 13, p.entry + d * 1.55, mult)
                self.assertTrue(p.protected)
                self.assertEqual(p.left, p.qty)
                self.assertGreaterEqual((p.stop - p.cover(mult)) * d, 0)
                self.assertEqual(advance(p, 14, p.stop, mult)[1], "移动保护")
                self.assertGreater(p.net, 0)
                p = example(d)
                advance(p, 13, p.entry + d * 1.55, mult)
                jump = p.entry - d * 2.5
                self.assertEqual(advance(p, 14, jump, mult)[0], adverse(jump, -d, 0.01, mult))
                self.assertLess(p.net, 0)

    def test_partial_costs_restored_and_progressive_trail(self):
        for d in (-1, 1):
            p = example(d)
            advance(p, 12, p.entry + d * 2.01)
            self.assertEqual(p.left, 1)
            first = adverse(p.entry + d * 2, -d, p.tick)
            fee = p.fees
            q = load_position(json.dumps(asdict(p)))
            self.assertIsInstance(q, AdaptivePosition)
            old = q.stop
            advance(q, 13, q.entry + d * 2.8)
            self.assertGreater((q.stop - old) * d, 0)
            self.assertEqual(q.fees, fee)
            price, reason = advance(q, 14, q.target)
            self.assertEqual(reason, "动态止盈")
            self.assertAlmostEqual(q.fees, FEE * (2 * q.entry + first + price))
            self.assertAlmostEqual(q.net, (first + price - 2 * q.entry) * d - q.fees)
            self.assertEqual(q.left, 0)

    def test_stop_force_and_time(self):
        p = example()
        self.assertEqual(p.advance(T + 14, p.target + 1, p.stop - 1, 244, 244)[1], "止损")
        p = example(qty=0.1)
        self.assertIsNone(advance(p, 12, 246.1))
        self.assertEqual(p.left, 0.1)
        self.assertEqual(advance(p, 13, 247, force="风险暂停")[1], "风险暂停")
        self.assertEqual(advance(example(), 1800, 244)[1], "持仓超时")

    def test_approval_and_isolation(self):
        model, report = approval()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "main.db"
            original = base.with_suffix(".okx72.sqlite3")
            original.write_bytes(b"original")
            for bad in (
                dict(report, passed=False),
                dict(report, pf=1.3),
                dict(report, stress_net=0),
                dict(report, calibration=dict(breakout=dict(calibration=19))),
                dict(report, plan="changed"),
            ):
                self.assertFalse(stage(base, bad, model))
            self.assertFalse(validated(report, dict(model, mode="split")))
            self.assertEqual(list(base.parent.iterdir()), [original])
            self.assertTrue(stage(base, report, model))
            approved = approved_trial(base, json.loads(base.with_suffix(".v3-approved.json").read_text()))
            self.assertEqual(approved.principal, 1000)
            self.assertEqual(approved.ledger()["max_positions"], 5)
            self.assertIsInstance(monitor_for(model), FlowMonitor)
            self.assertEqual(original.read_bytes(), b"original")
            with self.assertRaises(FileExistsError):
                stage(base, report, model)

    def test_live_position_restart(self):
        m, _ = approval()
        s = confirm(*fixture(), 70, 10)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "paper.db"
            p = V3Paper(path, m, T)

            def step(t, px):
                r = dict(row(T + t, "INTC", px=px), v3=s)
                with closing(p.connect()) as db:
                    p.step(db, [r], T + t)
                return p.state()

            step(10, 244)
            pos = step(11, 244)["positions"][0]
            self.assertAlmostEqual(pos["take"], pos["entry"] + 2.25 * s.distance, places=1)
            for t in range(12, 121):
                state = step(t, 244)
            self.assertLess(state["positions"][0]["take"], pos["take"])
            self.assertEqual(p.ledger()["trades"][0]["take"], state["positions"][0]["take"])
            protected = step(121, pos["entry"] + 1.1 * s.distance)["positions"][0]
            p = V3Paper(path, m, T + 122)
            final = step(122, protected["stop"] + 0.01)
            self.assertEqual(final["strategy"], "V3.5")
            self.assertEqual(final["count"], 1)
            self.assertEqual(final["history"][0]["reason"], "移动保护")
            self.assertAlmostEqual(final["balance"], 1000 + final["net"])
