from pathlib import Path
import tempfile
import unittest

from .v3_policy import (
    Position,
    RiskLimits,
    Signal,
    accept,
    signal,
    entry_filter,
    probability,
    microstructure,
    adverse,
    size_for,
)
from .v3_live import V3Paper, approved_trial
from .okx_swaps import SwapMonitor
from .swap_paper import CAPITAL

T = 1800000000
SPEC = dict(tickSz=0.01, ctVal=1, lotSz=0.1, minSz=0.1)
MODEL = dict(
    width=1,
    bias=2,
    mean=[0],
    weights=[0],
    slope=1,
    intercept=0,
    version=3,
    payoffs=dict(buckets=[[1, 1]], edges=[]),
    mode="split",
    choice="logistic-split",
    cutoff=T,
)


def event(sym="AAPL", side=1):
    return Signal(T, sym, side, 1.0, 100.0, (0.0001,))


def row(t, sym="AAPL", side=1, px=100):
    return dict(
        symbol=sym,
        v3=event(sym, side),
        at=t,
        expires_at=t + 5,
        warm=True,
        bid=px - 0.01,
        ask=px + 0.01,
        mark=px,
        flow=0.6 * side,
        funding_rate=0.0,
        funding_at=T + 5000,
        bid_size=100,
        ask_size=100,
        tick=0.01,
        lot=0.1,
        contract=1,
        minimum=0.1,
    )


def result():
    w = dict(net=10, trades=12, pf=1.6, drawdown=0.03, stress_net=2)
    return dict(
        w,
        passed=True,
        cutoff=T,
        choice=MODEL["choice"],
        selection={MODEL["choice"]: w},
        windows=[dict(w, start=T - i * 100, end=T - (i - 1) * 100) for i in (3, 2, 1)],
    )


class PolicyTest(unittest.TestCase):
    def test_trend_and_gap(self):
        bars = [[T + (i - 144) * 300, 100 + i, 101 + i, 99 + i, 101 + i, 10] for i in range(144)]
        s = signal("AAPL", bars, 0.01)
        self.assertEqual((s.at, s.side), (T, 1))
        self.assertIsNone(signal("AAPL", bars[1:], 0.01))
        bars[75][1] /= 8
        self.assertIsNone(signal("AAPL", bars, 0.01))
        bars[75][1] *= 8
        for b in bars[-13:-1]:
            b[5] = 0
        self.assertIsNone(signal("AAPL", bars, 0.01))
        bars[33][0] += 1
        self.assertIsNone(signal("AAPL", bars, 0.01))

    def test_stops_first_and_stress(self):
        nets = []
        for mult in (1, 2):
            p = Position.open(event(), 100, 2, SPEC, "split")
            price, reason = p.advance(T + 300, 103, 98, 101, 100, mult)
            self.assertEqual(reason, "止损")
            self.assertEqual(p.left, 0)
            self.assertLess(price, 99)
            nets.append(p.net)
        self.assertLess(nets[1], nets[0])

    def test_short_trailing(self):
        p = Position.open(event(side=-1), 100, 2, SPEC, "trailing")
        self.assertIsNone(p.advance(T + 300, 100, 98.5, 99, 100))
        self.assertEqual(p.stop, 99.5)
        self.assertEqual(p.advance(T + 600, 100, 99, 99, 99)[1], "止损")
        self.assertGreater(p.net, 0)

    def test_sizing(self):
        qty = size_for(event(), 100, SPEC, 1000, 1000)
        self.assertTrue(0 < qty * (1 + 100 * 0.0011 + 0.01) <= 2.5)
        self.assertEqual(size_for(event(), 100, SPEC, 1000, 1000, 0.05), 0)
        self.assertEqual(size_for(event("BTC"), 100, SPEC, 1000, 1000), 0)

    def test_flow_stale_and_funding(self):
        self.assertFalse(entry_filter(event(), 100, T + 1860))
        self.assertFalse(microstructure(event(), dict(row(T), flow=None)))
        self.assertFalse(microstructure(event(), dict(row(T), flow=-0.01)))
        self.assertTrue(microstructure(event(), row(T)))
        m = SwapMonitor(v3=True)
        m.checked = T
        inst = "BTC-USDT-SWAP"
        m.ticks[inst] = 0.01
        for i, d in enumerate(["buy", "sell"]):
            m.trade(dict(instId=inst, ts=T * 1000, sz=i + 1, side=d), T)
        self.assertAlmostEqual(m.state(T)[0]["flow"], -1 / 3)
        self.assertNotIn("flow", m.state(T + 6)[0])

    def test_limits(self):
        limits = RiskLimits()
        for i in range(3):
            limits.settled(T + i, -0.2)
        self.assertFalse(limits.allowed(T + 1801, event(), []))
        self.assertTrue(limits.allowed(T + 1802, event(), []))
        held = [Position.open(event(s), 100, 2, SPEC, "fixed") for s in ("AMD", "MU")]
        self.assertFalse(limits.allowed(T + 1900, event(), held))
        self.assertTrue(limits.allowed(T + 1900, event(side=-1), held))

    def test_validation(self):
        self.assertTrue(accept(result()))
        for key, value in [
            ("stress_net", 0),
            ("net", 0),
            ("pf", 1.3),
            ("trades", 0),
            ("drawdown", 0.10),
            ("pf", float("inf")),
        ]:
            r = result()
            r["windows"][0][key] = value
            self.assertFalse(accept(r))
        r = result()
        r["windows"][1]["start"] -= 1
        self.assertFalse(accept(r))

    def test_tree(self):
        m = dict(
            MODEL,
            trees=[
                dict(
                    decision_type="<=",
                    split_feature=0,
                    threshold=0.5,
                    left_child=dict(leaf_value=-1),
                    right_child=dict(leaf_value=1),
                )
            ],
        )
        self.assertLess(probability(m, [0.5]), 0.5)
        self.assertGreater(probability(m, [1]), 0.5)


class WalletTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "trial.db"
        self.p = V3Paper(self.path, MODEL, T)
        self.db = self.p.connect()
        self.addCleanup(self.db.close)

    def step(self, t, *rows):
        self.p.step(self.db, rows, t)
        return self.p.state()

    def enter(self):
        self.step(T, row(T))
        return self.step(T + 1, row(T + 1))["positions"][0]

    def test_partial_restart(self):
        opened = self.enter()
        partial = self.step(T + 3, row(T + 3, px=101.1))["positions"][0]
        self.assertLess(partial["qty"], opened["qty"])
        self.p = V3Paper(self.path, MODEL, T + 4)
        v = self.step(T + 4, row(T + 4, px=103))
        self.assertEqual(v["count"], 1)
        self.assertEqual(v["wins"], 1)
        self.assertAlmostEqual(v["balance"], CAPITAL + v["net"])
        self.assertEqual(len(v["positions"]), 0)
        entry = opened["entry"]
        sold = opened["qty"] - partial["qty"]
        gross = sold * (adverse(entry + 1, -1, 0.01) - entry) + partial["qty"] * (
            adverse(entry + 2, -1, 0.01) - entry
        )
        self.assertAlmostEqual(v["net"], gross - v["fees"])
        with self.assertRaises(ValueError):
            V3Paper(self.path, dict(MODEL, bias=-1), T + 5)

    def test_stale_and_gap(self):
        self.enter()
        v = self.step(T + 7, row(T + 1))
        self.assertIsNone(v["equity"])
        v = self.step(T + 24, row(T + 24, px=98), row(T + 24, "MU"))
        self.assertEqual(v["losses"], 1)
        self.assertEqual(v["gaps"], 1)
        self.assertFalse(v["positions"])

    def test_stale_signal_and_warmup(self):
        self.step(T, row(T))
        self.assertFalse(self.step(T + 1, dict(row(T + 1), warm=False))["positions"])
        self.assertFalse(self.step(T + 2, dict(row(T + 2), funding_at=T + 60))["positions"])
        self.assertFalse(self.step(T + 3, dict(row(T + 3), flow=None))["positions"])
        self.assertFalse(self.step(T + 61, row(T + 61))["positions"])

    def test_rejection_before_reset(self):
        old = self.path.with_suffix(".okx72.sqlite3")
        old.write_bytes(b"unchanged")
        r = result()
        r["windows"][0]["net"] = -1
        with self.assertRaises(ValueError):
            approved_trial(self.path, dict(report=r, model=MODEL))
        self.assertEqual(old.read_bytes(), b"unchanged")
        self.assertFalse(list(old.parent.glob("*.okx-v3-*.sqlite3")))
        approved = approved_trial(self.path, dict(report=result(), model=MODEL))
        self.assertEqual(approved.principal, 1000)
        self.assertEqual(approved.ledger()["trades"], [])
        self.assertEqual(old.read_bytes(), b"unchanged")
