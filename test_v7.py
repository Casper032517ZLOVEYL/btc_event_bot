"""V7 tests use synthetic quotes, in-memory predictions and temporary ledgers only."""

import json
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch
from . import v7_policy as policy, v7_history as history, v7_gate as gate
from .v7_long import long_pass, BLOCK
from .v4_release import approved, stage
from .v4_frozen import identity, forecast
from .v3_live import approved_trial, monitor_for
from .v34_data import START, END, DAY
from .test_v6 import signal

try:
    import numpy as np
    from . import v7_batch as batch, v7_models as models
    from .v7_screen import label
except ModuleNotFoundError as exc:
    if exc.name not in ("numpy", "lightgbm", "catboost", "sklearn", "graphviz"):
        raise
    batch = None


class TestRules(unittest.TestCase):
    def test_funding_is_lagged(self):
        rates = {0: -0.01, 28800: 0.01, 57600: 0.02}
        self.assertEqual(policy.published(28800, rates), -0.01)
        self.assertEqual(policy.published(29099, rates), -0.01)
        self.assertEqual(policy.published(29100, rates), 0.01)
        self.assertIsNone(policy.published(29099, {28800: 1}))
        self.assertIsNone(policy.published(29100, {28800: float("nan")}))

    def test_pattern_precedence(self):
        bars = [[i * 300, 100, 101, 99, 100, 10] for i in range(15)]
        bars[-1][1:] = [100, 100.6, 98, 100.5, 10]
        self.assertEqual(policy.pattern(bars, 1, -0.001)[:2], (1, 1))
        bars[-2][4] = 98.9
        self.assertEqual(policy.pattern(bars, 1, -0.001)[:2], (0, 1))
        bars[-2][4] = 100
        bars[-1][3] = 99.7
        self.assertEqual(policy.pattern(bars, 1, -0.001)[:2], (2, 1))
        self.assertIsNone(policy.pattern(bars, 1, None))
        self.assertIs(monitor_for({"version": 7}).confirm, policy.confirmed)

    def test_no_interpolation_or_partial_history_pass(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(history, "CACHE", Path(temp)):
            self.assertEqual(history.common_first(), history.JOIN)
            with self.assertRaises(FileNotFoundError):
                history.history("BTC")
        with self.assertRaises(ValueError):
            history.checked([0, 10, 12, 9, 13, 5])
        with self.assertRaises(ValueError):
            history.page("unknown", history.JOIN)
        self.assertFalse(gate.verify_history(dict(first=history.JOIN)))

    def test_long_screen_needs_breadth(self):
        def screen(seq):
            return long_pass([dict(n=15, sum_bp=s) for s in seq])

        self.assertFalse(screen([5, -1, -1, 1]))
        self.assertFalse(screen([1, 1, 1, -4]))
        self.assertTrue(screen([1, 1, 1, -2]))

    def test_profit_comparison_and_stress(self):
        r = dict(
            net=2,
            avg_net=0.05,
            trades=40,
            stress_trades=30,
            stress_net=0.5,
            flags={},
            stress_flags={},
            drawdown=0.01,
            stress_dd=0.02,
            reference=dict(net=1, avg_net=0.02, flags={}, stress_flags={}, trades=50),
        )
        self.assertTrue(gate.beats(r))
        for change in (
            dict(net=1),
            dict(avg_net=0.02),
            dict(stress_net=-1),
            dict(stress_dd=0.08),
            dict(flags={"possible_liquidation": 1}),
            dict(stress_flags={"gap": 1}),
        ):
            self.assertFalse(gate.beats(dict(r, **change)))
        self.assertEqual(len(set(gate.keys())), 24)

    def test_forecast_must_pay_and_have_favorable_space(self):
        def h(v):
            return dict(width=1, mean=[0], weights=[0], bias=v)

        m = dict(
            fields=[0],
            lo=[0],
            hi=[5],
            slope=1,
            offset=0,
            calibration=[1, 0],
            heads=dict(net=h(0.2), win=h(0.1), mfe=h(2), mae=h(1)),
        )
        bundle = dict(version=7, state="rule", pools={"coin": [5]}, models={"coin": m})
        self.assertTrue(forecast(bundle, signal())["allowed"])
        m["heads"]["mae"] = h(3)
        self.assertFalse(forecast(bundle, signal())["allowed"])
        m["heads"]["mae"] = h(0.3)
        m["offset"] = -0.3
        self.assertFalse(forecast(bundle, signal())["allowed"])
        self.assertIsNone(forecast(dict(bundle, pools={}), signal()))


@unittest.skipUnless(batch, "V7 research libraries required")
class TestResearch(unittest.TestCase):
    def test_numeric_frozen_models(self):
        x = np.random.default_rng(47).normal(size=(96, 6))
        for family in policy.FAMILIES:
            for clf in (True, False):
                y = x[:, 0] > 0 if clf else x[:, 0]
                m = models.train_head(family, clf, x, y)
                export = json.loads(json.dumps(models.portable(m, 6)))
                raw = np.array([policy.head(export, z) for z in x])
                if clf:
                    np.testing.assert_allclose(1 / (1 + np.exp(-raw)), m.predict_proba(x)[:, 1], atol=1e-9)
                else:
                    np.testing.assert_allclose(raw, m.predict(x), atol=1e-9)

    def test_excursion_stops_at_15_minutes(self):
        from .test_v6 import ReplayTests

        e = ReplayTests().event()
        key = "market", "hold30"
        e.quotes[12, 1:3] -= 2
        e.quotes[100, 1:3] += 2
        before = label(e, key)
        self.assertLess(before[0], 0)
        self.assertGreater(before[1], 2)
        self.assertGreater(before[2], 1)
        e.quotes[911, 1:3] += 25
        self.assertEqual(before, label(e, key))
        e.quotes[300, 0] = 0
        self.assertIsNone(label(e, key))

    def test_partial_run_cannot_open_holdout(self):
        with patch.object(batch, "jobs", return_value=[]), patch.object(
            batch.v7_long, "run", return_value={"rows": {}}
        ), patch.object(batch, "generate", return_value=([], {})) as gen, patch.object(
            batch, "development", return_value=({}, (1, "dummy", {}))
        ), patch.object(
            batch, "validate"
        ) as validate:
            report = batch.research(history.JOIN)
            self.assertTrue(report["preview"])
            self.assertFalse(report["wallet_changed"])
            self.assertFalse(report["historical_passed"])
            gen.assert_called_once()
            validate.assert_not_called()


class TestV7Release(unittest.TestCase):
    def test_only_complete_profitable_proof_can_create_paper(self):
        choice = "market-hold30-rule-linear"
        pools = dict(coin=[1], equity=[])
        model = dict(
            version=7,
            execution="market",
            mode="hold30",
            state="rule",
            family="linear",
            features=list(policy.FEATURES),
            plan=policy.PLAN,
            tier_id=policy.TIER_ID,
            cutoff=END - 9 * DAY,
            pools=pools,
            models={"coin": {"slope": 1}},
        )
        key = identity(model)
        perf = dict(
            trades=300,
            wins=170,
            pf=1.6,
            avg_net=0.04,
            payoff=1.6,
            win_rate=170 / 300,
            stress_trades=245,
            net=12,
            stress_net=3,
            flags={},
            stress_flags={},
            drawdown=0.03,
            stress_dd=0.04,
            reference=dict(net=1, avg_net=0.01, flags={}, stress_flags={}, trades=100),
        )
        raw = {}
        prior = {}
        for a in policy.ASSETS:
            for i in range(len(policy.STYLES)):
                ok = i in pools[a]
                windows = [
                    dict(
                        start=START + x * DAY,
                        end=START + y * DAY,
                        trades=15,
                        gross=2 if ok else -1,
                        flags={},
                    )
                    for x, y in ((0, 4), (4, 8), (8, 13))
                ]
                raw[f"{a}-{i}"] = dict(book=ok, admitted=ok, windows=windows)
                prior[f"{a}-{i}"] = dict(
                    passed=ok,
                    n=60,
                    windows=[
                        dict(
                            start=history.FIRST + k * BLOCK,
                            end=history.FIRST + (k + 1) * BLOCK,
                            n=15,
                            sum_bp=1 if ok else -1,
                        )
                        for k in range(4)
                    ],
                )
        long = dict(
            first=history.FIRST,
            end=START,
            rows=prior,
            audit={
                s: dict(
                    first=history.FIRST,
                    end=START,
                    bars=(START - history.FIRST) // 300,
                    rates=189,
                    sha256="a" * 64,
                )
                for s in policy.TIERS
            },
        )
        results = {n: dict(selection=dict(perf, net=-1)) for n in gate.keys()}
        results[choice] = dict(
            selection=perf,
            status="可比较",
            calibration={"coin": dict(slope=1, prob_slope=1, train=55, calibration=30)},
        )
        groups = {
            f"{o}-{m}": dict(raw=raw, pools=pools, diagnostic=False)
            for o in policy.EXECUTIONS
            for m in policy.MODES
        }
        dev = dict(choice=choice, results=results, groups=groups)

        def audit(days):
            return {sym: dict(matched_bars=288 * days, stale_with_trades=0) for sym in policy.TIERS}

        h = dict(
            version=7,
            model_id=key,
            plan=policy.PLAN,
            tier_id=policy.TIER_ID,
            development=dev,
            long=long,
            historical_passed=True,
            preview=False,
            overall=perf,
            frozen_at=END + 1,
            audit=audit(19),
            test_audit=audit(9),
            windows=[
                dict(start=END - i * DAY, end=END - (i - 3) * DAY, fixed=perf, expanding=perf)
                for i in (9, 6, 3)
            ],
        )
        b = dict(
            model_id=key,
            start=END + DAY,
            end=END + 4 * DAY,
            source_conflicts=0,
            audit=audit(3),
            metrics=perf,
        )
        bundle = dict(model=model, model_id=key, history=h, blind=b)
        with tempfile.TemporaryDirectory() as folder, patch(
            "btc_event_bot.v4_release.time.time", return_value=END + 5 * DAY
        ):
            path = Path(folder) / "fake.sqlite3"
            original = path.with_suffix(".okx72.sqlite3")
            original.write_bytes(b"old")
            self.assertTrue(approved(bundle))
            for change in (
                dict(historical_passed=False),
                dict(preview=True),
                dict(tier_id="wrong"),
                dict(overall=dict(perf, trades=299)),
                dict(overall=dict(perf, pf=1.3)),
                dict(overall=dict(perf, avg_net=0.001)),
            ):
                self.assertFalse(stage(path, dict(bundle, history=dict(h, **change))))
            self.assertFalse(stage(path, dict(bundle, blind=dict(b, metrics=dict(perf, stress_net=-1)))))
            self.assertFalse(path.with_suffix(".v3-approved.json").exists())
            self.assertTrue(stage(path, bundle))
            paper = approved_trial(path, json.loads(path.with_suffix(".v3-approved.json").read_text()))
            with closing(paper.connect()) as db:
                paper.step(db, [], END + 5 * DAY)
            self.assertEqual(paper.state()["strategy"], "V7")
            self.assertEqual(paper.state()["balance"], 1000.0)
            self.assertEqual(original.read_bytes(), b"old")
            with self.assertRaises(FileExistsError):
                stage(path, bundle)
