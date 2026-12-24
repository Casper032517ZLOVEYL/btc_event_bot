import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from .okx_swaps import STOCKS, COINS, PERIOD
from .test_v3 import T, row, result
from .test_v32 import pullback, model
from .v32_policy import limit, model_id
from .v33_policy import FIELDS, TARGET, enrich, expected_net
from .v33_release import stage
from .v3_live import approved_trial, monitor_for, proposal


def history(slope):
    bars = []
    for i in range(49):
        px = 240 - (48 - i) * slope
        bars.append([T - (49 - i) * 300, px, px, px, px, 1])
    return bars


def peers():
    return {sym: history(0.5 if sym == "AAPL" else -0.1) for sym in STOCKS}


def candidate():
    n = len(FIELDS)
    return dict(
        model(),
        target=TARGET,
        fields=list(FIELDS),
        width=n,
        lower=[-1.0] * n,
        upper=[1.0] * n,
        weights=[0.0] * n,
        mean=[0.0] * n,
    )


class ContextTest(unittest.TestCase):
    def test_side_and_order(self):
        s = pullback()
        for d in (1, -1):
            original = replace(s, side=d)
            new = enrich(original, peers())
            self.assertEqual(len(new.features), len(FIELDS))
            self.assertEqual(new.features[-1], original.features[-1])
            self.assertEqual(limit(original, 0.01), limit(new, 0.01))
            f = dict(zip(FIELDS, new.features))
            self.assertEqual(f["trend_alignment"], int(d > 0))
            for n, k in zip(("15m", "1h", "4h"), (3, 12, 48)):
                self.assertEqual(f["efficiency_" + n], d)
                self.assertEqual(f["rank_" + n], d)
                self.assertEqual(f["breadth_" + n], -d)
                self.assertAlmostEqual(f["median_" + n], d * (240 / (240 + k * 0.1) - 1))
                self.assertAlmostEqual(
                    f["excess_" + n], d * (240 / (240 - k * 0.5) - 240 / (240 + k * 0.1))
                )

    def test_isolation_and_ties(self):
        hist = peers()
        for sym in COINS:
            hist[sym] = history(0.5)
        s = pullback()
        self.assertEqual(enrich(s, hist), enrich(s, peers()))
        coin = replace(s, symbol="BTC")
        f = dict(zip(FIELDS, enrich(coin, hist).features))
        self.assertEqual(f["rank_1h"], 0)
        self.assertEqual(f["breadth_1h"], 1)
        hist["ETH"] = history(-0.1)
        self.assertAlmostEqual(dict(zip(FIELDS, enrich(coin, hist).features))["rank_4h"], 1 / 11)

    def test_alignment_and_integrity(self):
        s = pullback()
        for bad in (history(0)[:-1], history(0) + [[T, 0, 0, 0, 0, 1]], []):
            self.assertIsNone(enrich(s, dict(peers(), MU=bad)))
        for index, col, value in (
            (-1, 4, 241),
            (-1, 5, 0),
            (-3, 0, T),
            (-2, 1, 200),
            (-1, 4, float("nan")),
        ):
            h = peers()
            h["AAPL"][index][col] = value
            self.assertIsNone(enrich(s, h))
        h = peers()
        for sym in STOCKS[:4]:
            h[sym][-1][5] = 0
        self.assertIsNotNone(enrich(s, h))
        h[STOCKS[4]][-1][5] = 0
        self.assertIsNone(enrich(s, h))

    def test_monitor_waits_for_peers(self):
        monitor = monitor_for(candidate())
        self.assertTrue(monitor.market_context)
        self.assertFalse(monitor_for(model()).market_context)
        h = peers()
        key = "AAPL-USDT-SWAP"
        for sym in reversed(STOCKS):
            inst = sym + "-USDT-SWAP"
            monitor.plans[inst] = dict(until=T + PERIOD, v3=pullback() if inst == key else None)
            monitor._align(inst, T, h[sym])
            if sym != STOCKS[0]:
                self.assertNotIn("v3", monitor.plans[key])
        self.assertEqual(monitor.plans[key]["v3"], enrich(pullback(), h))

    def test_no_context_no_prediction(self):
        m = candidate()
        with self.assertRaises(ValueError):
            expected_net(m, pullback())
        s = enrich(pullback(), peers())
        px = limit(s, 0.01)
        q = dict(row(T, px=px - 0.1), v3=s)
        self.assertEqual(proposal(q, m, T)[1], px)
        for bad in (dict(q, flow=-1), dict(q, ask=s.anchor, bid=s.anchor - 0.01), dict(q, warm=False)):
            self.assertIsInstance(proposal(bad, m, T), str)
        self.assertIsInstance(proposal(q, dict(m, bias=0), T), str)
        self.assertIsInstance(proposal(q, m, T + 60), str)

    def test_release_gate(self):
        m = candidate()
        r = dict(
            result(),
            choice=m["choice"],
            selection={m["choice"]: dict(stress_net=1)},
            calibration=20,
            missing=0,
            conflicts=0,
            model_id=model_id(m),
            variant="full",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.db"
            for bad in (
                dict(r, variant="baseline"),
                dict(r, missing=1),
                dict(r, conflicts=1),
                dict(r, pf=1.3),
                dict(r, calibration=19),
                dict(r, stress_net=0),
                dict(r, passed=False),
            ):
                self.assertFalse(stage(path, bad, m))
            self.assertFalse(stage(path, r, dict(m, bias=1)))
            self.assertFalse(list(Path(tmp).iterdir()))
            self.assertTrue(stage(path, r, m))
            bundle = json.loads(path.with_suffix(".v3-approved.json").read_text())
            trial = approved_trial(path, bundle)
            self.assertEqual(trial.principal, 1000)
            with self.assertRaises(FileExistsError):
                stage(path, r, m)
            self.assertEqual(approved_trial(path, bundle).start, trial.start)
