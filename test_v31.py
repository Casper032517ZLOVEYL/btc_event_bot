import json
from pathlib import Path
import tempfile
import unittest
from dataclasses import replace

from .v31_factors import FIELDS, signal, expected_net
from .v31_release import stage
from .v3_live import V3Paper, approved_trial, monitor_for, proposal
from .test_v3 import T, row, result


def candles():
    return [[T + (i - 144) * 300, 100 + i, 101 + i, 99 + i, 101 + i, 10] for i in range(144)]


def fitted(value=0.2):
    n = len(FIELDS)
    return dict(
        version=3,
        cutoff=T,
        mode="fixed",
        choice="ridge-fixed",
        target="net_r",
        fields=list(FIELDS),
        width=n,
        bias=value,
        mean=[0.0] * n,
        weights=[0.0] * n,
        slope=1.0,
        intercept=0.0,
        lower=[-20.0] * n,
        upper=[20.0] * n,
    )


def quote(t):
    s = signal("AAPL", candles(), 0.01)
    return dict(row(t, px=s.anchor), v3=s)


class V31Test(unittest.TestCase):
    def test_signal_and_gaps(self):
        bars = candles()
        s = signal("AAPL", bars, 0.01)
        self.assertEqual(s.at, T)
        self.assertEqual(s.features[1:4], (1, 0, 0))
        self.assertEqual(len(s.features), len(FIELDS))
        self.assertIsNone(signal("AAPL", bars[:-1], 0.01))
        bars[30][0] += 300
        self.assertIsNone(signal("AAPL", bars, 0.01))
        bars = candles()
        bars[-2][5] = 0
        self.assertIsNone(signal("AAPL", bars, 0.01))
        bars = candles()
        bars[40][1] = bars[40][3] = 5
        self.assertIsNone(signal("AAPL", bars, 0.01))

    def test_pullback_and_range(self):
        bars = candles()
        bars[-2][3] = 239
        bars[-2][4] = 239
        bars[-1][1:5] = [239, 241, 238, 240]
        self.assertEqual(signal("AAPL", bars, 0.01).features[1:4], (0, 1, 0))
        bars = [[T + (i - 144) * 300, 100, 100.1, 99.9, 100, 100] for i in range(144)]
        for i in range(132, 143):
            bars[i][1:5] = [100, 100.3, 99.7, 100.05 if i % 2 else 99.95]
        bars[-2][4] = 100.3
        bars[-1][1:5] = [100.3, 100.31, 100.1, 100.2]
        s = signal("AAPL", bars, 0.01)
        self.assertEqual((s.side, s.features[1:4]), (-1, (0, 0, 1)))

    def test_net_score_and_live_filter(self):
        q = quote(T)
        self.assertIs(monitor_for(fitted()).signal_factory, signal)
        self.assertAlmostEqual(proposal(q, fitted(), T)[0], 0.2)
        self.assertIn("扣费", proposal(q, fitted(0), T))
        self.assertIn("扣费", proposal(q, fitted(-0.01), T))
        self.assertIsInstance(proposal(dict(q, flow=-0.5), fitted(), T), str)
        self.assertIsInstance(proposal(dict(q, funding_at=T + 200), fitted(), T), str)
        self.assertIsInstance(proposal(q, fitted(), T + 60), str)

    def test_clip_and_invalid_features(self):
        q = quote(T)
        model = fitted(0)
        model["weights"][0] = 1
        s = replace(q["v3"], features=(999,) + q["v3"].features[1:])
        self.assertEqual(expected_net(model, s), 20)
        with self.assertRaises(ValueError):
            expected_net(model, replace(s, features=(float("nan"),) + s.features[1:]))
        with self.assertRaises(ValueError):
            expected_net(dict(model, fields=model["fields"][::-1]), s)

    def test_paper_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = V3Paper(Path(tmp) / "paper.db", fitted(), T)
            db = p.connect()
            self.addCleanup(db.close)
            for t in (T, T + 1):
                p.step(db, [quote(t)], t)
            self.assertEqual(p.state()["strategy"], "V3.1")
            self.assertEqual(len(p.state()["positions"]), 1)
            p.step(db, [dict(quote(T + 2), bid=250.0, ask=250.02, mark=250.0)], T + 2)
            self.assertEqual(p.state()["count"], 1)
            self.assertGreater(p.state()["balance"], 1000)

    def test_stage_and_new_wallet_are_idempotent(self):
        r = result()
        r["choice"] = "ridge-fixed"
        r["selection"] = {"ridge-fixed": dict(stress_net=1)}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "index.db"
            old = path.with_suffix(".okx72.sqlite3")
            old.write_bytes(b"original")
            self.assertFalse(stage(path, dict(r, passed=False), fitted()))
            self.assertFalse(path.with_suffix(".v3-approved.json").exists())
            self.assertTrue(stage(path, r, fitted()))
            bundle = json.loads(path.with_suffix(".v3-approved.json").read_text())
            p = approved_trial(path, bundle)
            self.assertEqual(p.principal, 1000)
            self.assertEqual(p.ledger()["trades"], [])
            with self.assertRaises(FileExistsError):
                stage(path, r, fitted())
            self.assertEqual(old.read_bytes(), b"original")

    def test_no_cutover_on_empty_window(self):
        r = result()
        r["choice"] = "ridge-fixed"
        r["selection"] = {"ridge-fixed": dict(stress_net=1)}
        r["windows"][1]["trades"] = 0
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                approved_trial(Path(tmp) / "main.db", dict(report=r, model=fitted()))
            self.assertEqual(list(Path(tmp).iterdir()), [])


try:
    from .v31_study import split, replay, fit
    from .v31_diagnostics import attribution
    from .v3_study import Example
except ImportError:
    Example = None


@unittest.skipIf(Example is None, "Requires optional V3 training packages")
class ResearchTest(unittest.TestCase):
    def test_no_boundary_label(self):
        s = quote(T)["v3"]
        ex = Example(s, {}, 0, 0, [], {})
        self.assertFalse(split([ex], T, T + 1800))
        self.assertEqual(split([ex], T, T + 2100), [ex])

    def test_model_export_and_causal_clipping(self):
        s = quote(T)["v3"]

        def sample(i):
            obs = replace(s, features=(float(i),) + s.features[1:])
            return Example(obs, {}, 0, 0, [], {"fixed": (i % 9 - 4) / 5})

        rows = [sample(i) for i in range(500)]
        for method in ("ridge", "lightgbm"):
            m = fit(rows[:350], rows[350:], "fixed", method, T)
            self.assertLess(m["upper"][0], 350)
            self.assertEqual(expected_net(m, s), expected_net(json.loads(json.dumps(m)), s))

    def test_trade_audit_and_costs(self):
        s = quote(T)["v3"]
        bars = [[T + i * 300, 244, 244.2, 243.8, 244, 200] for i in range(6)]
        spec = dict(tickSz=0.01, lotSz=0.01, minSz=0.01, ctVal=1.0)
        e = Example(s, spec, 244, 1, bars, {})
        result = attribution(e, dict(fitted(), mode="split"))
        self.assertAlmostEqual(result["price"], 0.0)
        self.assertAlmostEqual(result["net"], result["price"] - result["fees"] - result["execution"])
        audit = []
        r = replay([e], [1], "fixed", audit=audit)
        self.assertEqual(r["trades"], 1)
        self.assertAlmostEqual(audit[0]["net"], r["net"])
        self.assertLess(replay([e], [1], "fixed", 2)["net"], r["net"])
        self.assertEqual(replay([e], [-0.1], "fixed")["trades"], 0)
