import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from .test_v3 import T, row, result
from .test_v31 import candles
from .v32_policy import FIELDS, TARGET, limit, signal, crossed, model_id
from .v32_release import stage
from .v3_live import approved_trial, monitor_for, proposal
from .v3_policy import Position


def pullback():
    bars = candles()
    bars[-2][3] = 239
    bars[-2][4] = 239
    bars[-1][1:5] = [239, 241, 238, 240]
    for b in bars:
        b[5] = 1000
    return signal("AAPL", bars, 0.01)


def model():
    n = len(FIELDS)
    return dict(
        version=3,
        target=TARGET,
        cutoff=T,
        mode="split",
        choice="ridge-split",
        fields=list(FIELDS),
        width=n,
        lower=[-1.0] * n,
        upper=[1.0] * n,
        mean=[0.0] * n,
        weights=[0.0] * n,
        bias=0.05,
        slope=1.0,
        intercept=0.0,
    )


class PullbackTest(unittest.TestCase):
    def test_direction_and_cost(self):
        self.assertIsNone(signal("AAPL", candles(), 0.01))
        s = pullback()
        self.assertEqual(s.side, 1)
        self.assertEqual(len(s.features), len(FIELDS))
        self.assertAlmostEqual(s.features[-1], 2.0)
        self.assertLessEqual(s.features[25], 0.25)

    def test_limit_both_sides(self):
        for d in (-1, 1):
            s = replace(pullback(), side=d)
            px = limit(s, 0.01)
            self.assertGreater((s.anchor - px) * d, 0.0)
            self.assertFalse(crossed(s, px, 0.01))
            self.assertTrue(crossed(s, px - d * 0.05, 0.01))
            self.assertFalse(crossed(s, px - d * 0.05, 0.01, 2))

    def test_tick_and_first_minute(self):
        s = pullback()
        self.assertIs(monitor_for(model()).signal_factory, signal)
        q = dict(row(T, px=limit(s, 0.01) - 0.1), v3=s)
        self.assertEqual(proposal(q, model(), T)[1], limit(s, 0.01))
        self.assertIsInstance(proposal(q, model(), T + 60), str)
        self.assertIsInstance(proposal(dict(q, flow=-1), model(), T), str)
        self.assertIsInstance(proposal(q, dict(model(), bias=0), T), str)
        self.assertIsInstance(proposal(dict(q, ask=s.anchor, bid=s.anchor - 0.01), model(), T), str)

    def test_validation_and_restart(self):
        m = model()
        r = dict(
            result(),
            choice=m["choice"],
            selection={m["choice"]: dict(stress_net=1)},
            calibration=20,
            missing=0,
            conflicts=0,
            model_id=model_id(m),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "main.db"
            self.assertFalse(stage(path, dict(r, calibration=4), m))
            flat = dict(m, slope=0.0)
            self.assertFalse(stage(path, dict(r, model_id=model_id(flat)), flat))
            for bad in (dict(r, missing=1), dict(r, conflicts=1), dict(r, stress_net=0), dict(r, pf=1.3)):
                self.assertFalse(stage(path, bad, m))
            self.assertFalse(stage(path, r, dict(m, bias=100)))
            self.assertFalse(list(Path(tmp).iterdir()))
            self.assertTrue(stage(path, r, m))
            bundle = json.loads(path.with_suffix(".v3-approved.json").read_text())
            p = approved_trial(path, bundle)
            self.assertEqual(p.principal, 1000)
            with self.assertRaises(FileExistsError):
                stage(path, r, m)
            self.assertEqual(approved_trial(path, bundle).start, p.start)


try:
    from .v32_study import Sample, entry, step, replay, isolated, comparison
except ImportError:
    Sample = None


@unittest.skipIf(Sample is None, "Requires research packages")
class MinuteReplayTest(unittest.TestCase):
    def sample(self):
        s = pullback()
        bars = [[T + 60 * i, 240, 240.1, 239.95, 240.0, 500] for i in range(30)]
        bars[0][3] = 239.4
        return Sample(s, dict(tickSz=0.01, lotSz=0.1, minSz=0.1, ctVal=1.0), bars, {})

    def test_never_chase(self):
        e = self.sample()
        e.bars[0][3] = limit(e.s, 0.01)
        self.assertEqual(entry(e), "touch")
        e.bars[0][3] = 239.98
        e.bars[1][3] = 239
        self.assertEqual(entry(e), "unreached")
        self.assertIsNone(isolated(e))
        e.bars[0][5] = 0
        self.assertEqual(entry(e), "zero_volume")
        self.assertEqual(replay([e], [1])[0]["skips"], {"zero_volume": 1})

    def test_first_minute_adverse_first(self):
        e = self.sample()
        p = Position.open(e.s, entry(e), 1, e.spec, "split")
        e.bars[0][2] = 260
        self.assertIsNone(step(p, e.bars[0], 1, False))
        self.assertEqual(p.left, 1)
        e.bars[0][3] = 220
        self.assertEqual(step(p, e.bars[0], 1, False)[1], "止损")

    def test_same_signal_comparison(self):
        e = self.sample()
        comp = comparison([e])
        self.assertEqual(comp["paired"], 1)
        self.assertGreater(comp["delta_r"], 0)
        self.assertLess(comp["limit"]["stress_net"], comp["limit"]["net"])
        self.assertEqual(replay([e], [0])[0]["trades"], 0)
        trade = replay([e], [1])[1][0]
        self.assertEqual(trade["closed"], T + 1800)
        self.assertAlmostEqual(trade["net"] / (trade["qty"] * e.s.distance), isolated(e))
