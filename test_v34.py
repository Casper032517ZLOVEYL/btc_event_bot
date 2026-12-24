import json
import unittest
import tempfile
from pathlib import Path
from dataclasses import replace
from .test_v3 import T, row, result
from .test_v31 import candles
from .test_v33 import candidate
from .v3_live import monitor_for, approved_trial, proposal
from .v34_policy import PLAN, FIELDS, TARGET, signal, route, confirm
from .v34_data import END, DAY, UNIVERSE
from .v34_live import depth, FlowMonitor
from .v34_release import stage
from .v32_policy import model_id
from .v33_policy import enrich, group


def fixture():
    b = candles()
    for r in b:
        r[5] = 1000
    s = signal("INTC", b, 0.01)
    s = enrich(s, {sym: b for sym in group(s.symbol)})
    books = [[(T + i) * 1000 - 1, 243.99, 244.01, 50, 40, 120, 60] for i in range(6, 11)]
    return s, books


def bundle():
    n = len(FIELDS)
    m = dict(
        candidate(),
        cutoff=END,
        target=TARGET,
        fields=list(FIELDS),
        width=n,
        lower=[-1.0] * n,
        upper=[1.0] * n,
        mean=[0.0] * n,
        weights=[0.0] * n,
    )
    model = dict(
        version=3,
        cutoff=END,
        target=TARGET,
        models=dict(breakout=m),
        universe=list(UNIVERSE),
        mode="split",
        choice="regime-ridge",
        plan=PLAN,
    )
    w = dict(net=1, pf=1.4, stress_net=0.1, trades=12, gaps=0, stress_gaps=0, drawdown=0.01)
    report = dict(
        w,
        calibration=dict(breakout=dict(calibration=20)),
        counts=dict(bars=32256, volume_conflicts=0),
        model_id=model_id(model),
        cutoff=END,
        choice=model["choice"],
        plan=PLAN,
        passed=True,
        selection={model["choice"]: w},
        windows=[dict(w, start=END - i * DAY, end=END - (i - 3) * DAY) for i in (9, 6, 3)],
    )
    return model, report


class FlowTests(unittest.TestCase):
    def test_routes(self):
        b = candles()
        self.assertEqual(route(b, 1, 2)[:2], (0, 1))
        self.assertIsNone(route(b, 2, 2))
        b[-2][4] = b[-3][2]
        self.assertIsNone(route(b, 1, 2))
        b[-1][1] = 240
        self.assertEqual(route(b, 1, 2)[:2], (1, 1))
        b[-1][1:5] = [231, 233, 220, 232]
        self.assertEqual(route(b, 0, 2)[:2], (2, 1))
        b[-1][2] = 250
        self.assertIsNone(route(b, 0, 2))

    def test_pressure_and_aggression(self):
        s, books = fixture()
        q = confirm(s, books, 70, 10)
        self.assertEqual(len(q.features), len(FIELDS))
        self.assertEqual(q.features[-1], s.features[-1])
        self.assertAlmostEqual(q.features[-4], 0.75)
        for buy, sell in ((0, 0), (5, 0), (10, 70)):
            self.assertIsNone(confirm(s, books, buy, sell))
        sell_books = [r[:5] + [60, 120] for r in books]
        self.assertIsNone(confirm(s, sell_books, 70, 10))
        self.assertIsNotNone(confirm(replace(s, side=-1), sell_books, 10, 70))
        books[-1][0] += 2
        self.assertIsNone(confirm(s, books, 70, 10))

    def test_monitor(self):
        s, books = fixture()
        m = monitor_for(bundle()[0])
        self.assertIsInstance(m, FlowMonitor)
        inst = "INTC-USDT-SWAP"
        m.warm[inst] = T - 40
        m.books[inst] = books
        msg = dict(instId=inst, ts=(T + 8) * 1000, side="buy", sz=30, tradeId=1)
        m.trade(msg, T + 9)
        m.trade(msg, T + 9)
        m.trade(dict(msg, side="sell", sz=100, tradeId=2, ts=(T + 10) * 1000), T + 10)
        self.assertEqual(m.volumes[inst][0][1], 30)
        self.assertIsNone(m.decision(inst, s, T + 10))
        self.assertIsNone(m.decision(inst, s, T + 11))
        m.quotes[inst] = dict(at=T + 10.8)
        self.assertEqual(m.decision(inst, s, T + 11), confirm(s, books, 30, 0))
        m.disconnected()
        self.assertIsNone(m.decision(inst, s, T + 12))

    def test_book_order(self):
        m = dict(ts=T * 1000, bids=[[100 - i, 2] for i in range(5)], asks=[[101 + i, 1] for i in range(5)])
        self.assertEqual(depth(m)[-2:], (10, 5))
        with self.assertRaises(ValueError):
            depth(dict(m, bids=m["bids"][::-1]))

    def test_risk(self):
        m, _ = bundle()
        s = confirm(*fixture(), 70, 10)
        q = dict(row(T + 11, sym="INTC", px=244), v3=s)
        self.assertIsInstance(proposal(q, m, T + 11), tuple)
        for r in (
            dict(q, at=T + 10),
            dict(q, flow=-0.1),
            dict(q, mark=None),
            dict(q, funding_at=T + 30),
            dict(q, warm=False),
        ):
            self.assertIsInstance(proposal(r, m, T + 11), str)
        self.assertIsInstance(proposal(q, m, T + 14), str)

    def test_wallet(self):
        m, r = bundle()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "trial.db"
            for bad in (
                dict(r, stress_net=0),
                dict(r, passed=False),
                dict(r, gaps=1),
                dict(r, calibration=dict(breakout=dict(calibration=19))),
            ):
                self.assertFalse(stage(p, bad, m))
            self.assertFalse(stage(p, r, dict(m, universe=["BTC"])))
            self.assertFalse(list(p.parent.iterdir()))
            self.assertTrue(stage(p, r, m))
            trial = approved_trial(p, json.loads(p.with_suffix(".v3-approved.json").read_text()))
            self.assertEqual(trial.principal, 1000)
            self.assertEqual(trial.ledger()["max_positions"], 5)
            with self.assertRaises(FileExistsError):
                stage(p, r, m)


try:
    import numpy as np
    from .v34_books import sample
    from .v34_study import first_update, Opportunity, simulate
except ImportError:
    sample = None


@unittest.skipIf(sample is None, "Requires research dependencies")
class ReplayTests(unittest.TestCase):
    def test_l2_cutoff_delete_reset(self):
        base = dict(
            instId="INTC",
            action="snapshot",
            ts=T * 1000 + 10,
            bids=[[100 - i, 2] for i in range(6)],
            asks=[[101 + i, 1] for i in range(6)],
        )
        change = dict(base, action="update", ts=(T + 1) * 1000, bids=[[100, 0]], asks=[])
        reset = dict(base, ts=(T + 2) * 1000)
        q = sample([base, change, reset], "INTC", T, 3)
        self.assertEqual(list(q[:, 1]), [100, 99, 100])
        self.assertEqual(list(q[:, 5]), [10, 10, 10])
        with self.assertRaises(ValueError):
            sample([change], "INTC", T, 3)
        with self.assertRaises(ValueError):
            sample([base, reset, change], "INTC", T, 3)

    def test_next_quote_and_cost(self):
        s = confirm(*fixture(), 70, 10)
        q = np.array([[(T + i) * 1000 - 1, 243.99, 244.01, 50, 40, 120, 60] for i in range(1, 1816)])
        vol = np.ones((32, 2))
        q[10, 0] = q[9, 0]
        self.assertEqual(first_update(s, q, vol), 12)
        vol[-1, 1] = 1000
        self.assertEqual(first_update(s, q, vol), 12)
        q[11:, 1:3] = 244, 244.02
        e = Opportunity(s, dict(tickSz=0.01, ctVal=1, lotSz=0.1, minSz=0.1), q, 12, {})
        stats, trades = simulate([(1, e)], 1)
        self.assertEqual(stats["trades"], 1)
        self.assertEqual(trades[0]["at"], T + 12)
        self.assertEqual(trades[0]["closed"], T + 1800)
        self.assertLess(simulate([(1, e)], 2)[0]["net"], stats["net"])
