"""Offline V6 risk invariants, replay and deployment barriers."""

from dataclasses import asdict, replace
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from . import v6_policy as policy
from .test_v4_batch import S, SPEC
from .v4_policy import risk_terms as old_risk
from .v4_release import stage
from .okx_swaps import SYMBOLS

try:
    import numpy as np
    from . import v6_batch as batch
    from .v4_replay import Event
    from .v6_raw import label, replay, split
except ModuleNotFoundError as exc:
    if exc.name not in ("numpy", "sklearn", "lightgbm"):
        raise
    batch = None


def signal(symbol="BTC", distance=0.3, side=1):
    f = (5,) + S.features[1:]
    return replace(S, symbol=symbol, distance=distance, side=side, features=f)


class RiskTests(unittest.TestCase):
    def test_tiers_and_actual_leverage(self):
        self.assertEqual(set(SYMBOLS.values()), set(policy.TIERS))
        for sym in ("BTC", "ETH"):
            s = signal(sym)
            self.assertIsNone(old_risk(s, 100, 0.01))
            unit, lev, mmr = policy.risk_terms(s, 100, 0.01)
            self.assertTrue(1 <= lev <= min(policy.TIERS[sym]["maximum"], 10))
            self.assertGreater(1 / lev - mmr, 4 * unit / 100)
            self.assertLess(policy.risk_terms(signal(sym, 6), 100, 0.01)[1], lev)
        self.assertIsNone(policy.risk_terms(signal("UNKNOWN"), 100, 0.01))
        self.assertIsNone(policy.risk_terms(signal(distance=30), 100, 0.01))
        self.assertIsNone(policy.risk_terms(signal(), float("nan"), 0.01))

    def test_cost_depth_budget_and_margin_caps(self):
        s = signal(distance=1)
        size = policy.sizing
        qty, lev, _, unit = size(s, 100, SPEC, 50, 1000, 1000, 0)
        self.assertLessEqual(qty * unit, 2.5)
        self.assertGreater(qty * unit, 2.45)
        f = list(s.features)
        f[policy.COST] = 0.5
        high = replace(s, features=tuple(f))
        self.assertLessEqual(size(high, 100, SPEC, 50, 1000, 1000, 0)[0] * unit, 1.25)
        self.assertLessEqual(size(s, 100, SPEC, 50, 1000, 1000, 14)[0] * unit, 1)
        self.assertLessEqual(size(s, 100, SPEC, 0.10, 1000, 1000, 0)[0], 0.1)
        self.assertLessEqual(size(s, 100, SPEC, 50, 1000, 5, 0)[0] * 100 / lev, 5)
        self.assertIsNone(size(s, 100, SPEC, 50, 1000, 1000, 15))
        self.assertIsNone(size(s, 100, SPEC, 0.001, 1000, 1000, 0))
        self.assertIsNone(size(s, 100, SPEC, 50, 1000, 1000, -1))
        self.assertLessEqual(size(signal(), 100, SPEC, 50, 1000, 1000, 0)[0] * 100, 500)
        spec = dict(SPEC, ctVal=0.1, lotSz=0.1)
        self.assertAlmostEqual(size(s, 100, spec, 1, 1000, 1000, 0)[0], 0.1)

    def test_extension_is_profitable_after_costs_only(self):
        for d in (1, -1):
            s = signal(distance=1, side=d)
            for gain, should_close in ((0.05, True), (0.45, False)):
                p = policy.ProtectedRunner.create(s, 100, 1, SPEC, "hold240", s.at + 3600)
                x = 100 + d * gain
                result = p.advance(s.at + 1800, x, x, x, x)
                self.assertEqual(bool(result), should_close)
                if not result:
                    self.assertEqual(p.advance(s.at + 3540, x, x, x, x)[1], "资金费前退出")
                else:
                    self.assertLess(p.net, 0)
            p = policy.ProtectedRunner.create(s, 100, 1, SPEC, "hold30", s.at + 28800)
            x = 100 + d * 0.45
            self.assertEqual(p.advance(s.at + 1800, x, x, x, x)[1], "持仓超时")

    def test_failed_approval_cannot_write_wallet(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.sqlite3"
            self.assertFalse(
                stage(path, dict(model=dict(version=6), history=dict(historical_passed=False)))
            )
            self.assertFalse(list(path.parent.iterdir()))


@unittest.skipUnless(batch, "Research libraries needed")
class ReplayTests(unittest.TestCase):
    def event(self, side=1):
        s = signal(distance=1, side=side)
        q = np.tile(np.array([0, 99.99, 100.01, 50, 50, 100, 100]), (14400, 1))
        q[:, 0] = (np.arange(1, 14401) + s.at) * 1000 - 1
        q[11:, 1:3] += side * 0.5
        marks = {t: (98, 102) for t in range(s.at, s.at + 14700, 300)}
        return Event(s, SPEC, q, 11, {}, marks, s.at + 28800)

    def test_single_label_matches_portfolio_and_timeout(self):
        for side in (1, -1):
            e = self.event(side)
            for minutes in policy.MINUTES:
                key = "market", f"hold{minutes}"
                m, records = replay([(1, e)], key)
                r = records[0]
                self.assertEqual(r["closed"], e.s.at + minutes * 60)
                self.assertEqual(m["extended"], int(minutes > 30))
                self.assertAlmostEqual(r["net"], label(e, key)[0] * r["qty"] * e.s.distance)
                self.assertAlmostEqual(m["gross"] - m["fees"] - m["spread"] - m["slippage"], m["net"])
                self.assertGreater(m["net"], m["stress_net"])
                self.assertFalse(m["flags"])

    def test_gap_after_extension_and_funding_cutoff(self):
        e = self.event()
        key = "market", "hold120"
        e.quotes[1805, 0] = 0
        self.assertIsNone(label(e, key))
        self.assertTrue(replay([(1, e)], key)[0]["flags"]["gap"])
        e = self.event()
        e.calendar = e.s.at + 3600
        m, records = replay([(1, e)], key)
        self.assertEqual(records[0]["closed"], e.calendar - 60)
        self.assertFalse(m["flags"])

    def test_boundary_and_validation_lock(self):
        e = self.event()
        self.assertFalse(split([e], e.s.at, e.s.at + 14400))
        self.assertTrue(split([e], e.s.at, e.s.at + 14401))
        e.calendar = e.s.at + 3600
        self.assertFalse(split([e], e.s.at, e.calendar - 60))
        self.assertTrue(split([e], e.s.at, e.calendar))
        with patch.object(batch, "jobs", return_value=[]), patch.object(
            batch, "generate", return_value=([], {})
        ) as gen, patch.object(batch, "development", return_value=({}, None)), patch.object(
            batch, "validate"
        ) as verify:
            out = batch.research()
            gen.assert_called_once_with(batch.SYMS, batch.START, batch.TEST, policy=policy)
            verify.assert_not_called()
            self.assertFalse(out["historical_passed"])
            self.assertFalse(out["wallet_changed"])


class ReleaseTests(unittest.TestCase):
    def test_position_recovers_after_restart(self):
        from .v3_live import load_position, monitor_for
        from .v4_live import size
        from .v4_frozen import forecast

        s = signal(distance=1)
        self.assertIsNone(forecast(dict(version=6, pools={"coin": [2]}), s))
        self.assertIs(monitor_for(dict(version=6)).confirm, policy.confirmed)
        position = policy.ProtectedRunner.create(s, 100, 1, SPEC, "hold120", s.at + 28800)
        position.advance(s.at + 1800, 100.5, 100.5, 100.5, 100.5)
        previous = load_position(json.dumps(asdict(position)))
        self.assertIsInstance(previous, policy.ProtectedRunner)
        self.assertTrue(previous.checked)
        self.assertEqual(previous.timeout, 7200)
        self.assertEqual(previous.advance(s.at + 7200, 100.5, 100.5, 100.5, 100.5)[1], "持仓超时")
        self.assertEqual(
            size(s, 100, SPEC, 50, 1000, 1000, [], engine=policy),
            policy.sizing(s, 100, SPEC, 50, 1000, 1000, 0),
        )

    def test_paper_only_after_every_gate(self):
        from contextlib import closing
        from .v3_live import approved_trial
        from .v4_frozen import identity
        from .v34_data import START, DAY, END
        from .v4_release import approved

        pools = {"coin": [5], "equity": []}
        model = dict(
            version=6,
            execution="market",
            mode="hold60",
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
        )
        raw = {}
        for a in policy.ASSETS:
            for style in policy.FOCUS:
                ok = style in pools[a]
                windows = [
                    dict(
                        start=START + i * DAY,
                        end=START + j * DAY,
                        trades=15,
                        gross=2 if ok else -1,
                        flags={},
                    )
                    for i, j in ((0, 4), (4, 8), (8, 13))
                ]
                raw[f"{a}-{style}"] = dict(asset=a, style=style, passed=ok, windows=windows)
        choice = "market-hold60-rule-linear"
        results = {
            f"{method}-hold{length}-rule-{family}": dict(selection=dict(perf, net=-1))
            for length in policy.MINUTES
            for method in ("market", "limit")
            for family in ("linear", "tree", "meta")
        }
        results[choice] = dict(
            selection=perf, status="可比较", calibration={"coin": dict(slope=1, calibration=30)}
        )
        dev = dict(choice=choice, results=results, groups={"market-hold60": dict(pools=pools, raw=raw)})

        def audit(days):
            return {sym: dict(matched_bars=288 * days, stale_with_trades=0) for sym in policy.TIERS}

        h = dict(
            version=6,
            model_id=key,
            plan=policy.PLAN,
            tier_id=policy.TIER_ID,
            development=dev,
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
            original.write_bytes(b"previous")
            self.assertFalse(stage(path, dict(bundle, blind=dict(b, metrics=dict(perf, stress_net=-1)))))
            self.assertFalse(stage(path, dict(bundle, history=dict(h, tier_id="wrong"))))
            self.assertFalse(stage(path, dict(bundle, history=dict(h, overall=dict(perf, trades=299)))))
            self.assertFalse(path.with_suffix(".v3-approved.json").exists())
            raw["coin-5"]["windows"][0]["gross"] = -10
            self.assertFalse(approved(bundle))
            raw["coin-5"]["windows"][0]["gross"] = 2
            self.assertTrue(stage(path, bundle))
            paper = approved_trial(path, json.loads(path.with_suffix(".v3-approved.json").read_text()))
            with closing(paper.connect()) as db:
                paper.step(db, [], END + 5 * DAY)
            self.assertEqual(paper.state()["strategy"], "V6")
            self.assertEqual(paper.state()["balance"], 1000.0)
            self.assertEqual(original.read_bytes(), b"previous")
            with self.assertRaises(FileExistsError):
                stage(path, bundle)
