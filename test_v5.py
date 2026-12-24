import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from . import v5_policy as policy
from .v3_live import approved_trial, monitor_for
from .v4_frozen import forecast
from .v4_release import stage
from .test_v4_batch import S, SPEC

try:
    from .v5_batch import replay, split, CAL, research
    from .v4_replay import Event, simulate
    import numpy as np
except ModuleNotFoundError as exc:
    if exc.name not in ("numpy", "lightgbm", "sklearn"):
        raise
    replay = None


class RawTests(unittest.TestCase):
    def test_gate_counts_and_independence(self):
        windows = [dict(trades=10, gross=g, flags={}) for g in (1.0, 2.0, -2.0)]
        self.assertTrue(policy.passed(windows))
        for fields in (dict(flags={"gap": 1}), dict(trades=9), dict(gross=-3.0)):
            self.assertFalse(policy.passed(windows[:2] + [dict(windows[2], **fields)]))
        self.assertFalse(policy.passed([dict(w, gross=g) for w, g in zip(windows, (5, -1, -1))]))

    def test_admission_is_by_asset_and_style(self):
        pools = {"coin": [0], "equity": [2]}
        self.assertFalse(policy.accepted(S, pools))
        self.assertTrue(policy.accepted(replace(S, symbol="BTC"), pools))
        self.assertIsNone(forecast(dict(version=5, pools=pools), S))
        self.assertIs(monitor_for(dict(version=5)).confirm, policy.confirmed)

    def test_routes_and_direction(self):
        bars = [[i * 300, 100, 101, 99, 100, 40] for i in range(13)]
        for i in range(9, 12):
            bars[i][2:4] = [100.2, 99.8]
        bars[-1][1:5] = [100, 101, 99.99, 100.5]
        self.assertEqual(policy.route(bars, 1, 1, 1, 1, -0.5, 0.5)[0], 0)
        bars[-1][1:5] = [100, 100.1, 99, 99.5]
        self.assertEqual(policy.route(bars, -1, -1, 1, 1, -0.5, 0.5)[0], 0)
        bars[-1][1:5] = [100, 100.2, 99.9, 100.1]
        for args, index in [
            ((1, 1, 1, 0, 0, 0), 1),
            ((0, 1, 1, 0.7, -0.01, 0), 3),
            ((0, 1, 1, 0, 0, 0.01), 4),
        ]:
            self.assertEqual(policy.route(bars, *args)[0], index)
        bars[-1][1:5] = [100, 100, 98, 99.1]
        self.assertEqual(policy.route(bars, 0, 1, 1, 0, 0, 0)[0], 2)
        self.assertEqual(policy.route(bars, -1, 1, 1, 0, 0, 0)[0], 5)

    def test_live_history_does_not_accept_gaps(self):
        b = [[i * 300, 100, 100.5, 99.5, 100, 25] for i in range(144)]
        self.assertIsNotNone(policy.context("MU", b, 0.01, {}, b))
        b[30][0] += 300
        self.assertIsNone(policy.context("MU", b, 0.01, {}, b))

    def test_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "btc.sqlite3"
            b = {"model": {"version": 5}, "history": {"historical_passed": True}}
            self.assertFalse(stage(p, b))
            with self.assertRaises(ValueError):
                approved_trial(p, b)
            self.assertFalse(list(p.parent.iterdir()))


@unittest.skipUnless(replay, "Research libraries needed")
class ReplayTests(unittest.TestCase):
    def event(self, side):
        s = replace(S, side=side)
        q = np.array([[(s.at + i) * 1000 - 1, 99.99, 100.01, 50, 50, 100, 100] for i in range(1, 1816)])
        marks = {t: (96, 104) for t in range(S.at, S.at + 2100, 300)}
        return Event(s, SPEC, q, 11, {}, marks, S.at + 28800)

    def test_mid_uses_actual_quantities_on_both_exits(self):
        for d in (-1, 1):
            e = self.event(d)
            e.quotes[11, 1:3] += d * 1.8
            e.quotes[12, 1:3] += d * 0.1
            m, records = replay([(1, e)], "market")
            ref, control = simulate([(1, e)], "market", "runner", 1)
            self.assertEqual(ref["net"], m["net"])
            r = records[0]
            self.assertEqual(r["closed"], S.at + 13)
            half = int(r["qty"] / 0.02 + 1e-9) * 0.01
            self.assertAlmostEqual(m["gross"], 1.8 * half + 0.1 * (r["qty"] - half))
            self.assertAlmostEqual(m["spread"], 0.02 * r["qty"])
            self.assertAlmostEqual(m["gross"] - m["spread"] - m["slippage"] - m["fees"], m["net"])

    def test_limit_and_no_trade(self):
        e = self.event(1)
        self.assertEqual(replay([(1, e)], "limit")[0]["trades"], 0)
        e.quotes[11, 1:3] -= 0.1
        m, records = replay([(1, e)], "limit")
        self.assertEqual(m["trades"], 1)
        self.assertLess(m["limit_delta"], 0)
        self.assertAlmostEqual(
            m["gross"] + m["limit_delta"] - m["spread"] - m["slippage"] - m["fees"], m["net"]
        )

    def test_purge_boundaries_and_holdout(self):
        e = self.event(1)
        e.s = replace(e.s, at=CAL - 1800)
        self.assertFalse(split([e], CAL - 86400, CAL))
        with patch("btc_event_bot.v5_batch.jobs", return_value=[]), patch(
            "btc_event_bot.v5_batch.generate", return_value=([], {})
        ) as gen, patch("btc_event_bot.v5_batch.development", return_value=({}, None)), patch(
            "btc_event_bot.v5_batch.validate"
        ) as verify:
            result = research()
            self.assertEqual(gen.call_count, 1)
            verify.assert_not_called()
            self.assertFalse(result["historical_passed"])
            self.assertFalse(result["wallet_changed"])


class PaperOnlyTests(unittest.TestCase):
    def test_frozen_family_and_blind_gates_before_switch(self):
        from .v4_frozen import identity
        from .v34_data import START, DAY, END
        from .okx_swaps import SYMBOLS
        from .v4_release import approved
        from contextlib import closing

        pools = {"coin": [], "equity": [0]}
        model = dict(
            version=5,
            execution="market",
            mode="runner",
            state="rule",
            family="linear",
            features=list(policy.FEATURES),
            plan=policy.PLAN,
            cutoff=END - 9 * DAY,
            pools=pools,
            models={"equity": {"slope": 1}},
        )
        key = identity(model)
        perf = dict(
            trades=300,
            wins=165,
            pf=1.8,
            avg_net=0.04,
            payoff=1.6,
            win_rate=0.55,
            stress_trades=240,
            net=12,
            stress_net=4,
            flags={},
            stress_flags={},
            drawdown=0.03,
            stress_dd=0.04,
        )
        raw = {}
        for a in policy.ASSETS:
            for style in range(6):
                accept = style in pools[a]
                windows = [
                    dict(
                        start=START + i * DAY,
                        end=START + j * DAY,
                        trades=15,
                        gross=1 if accept else -1,
                        flags={},
                    )
                    for i, j in ((0, 4), (4, 8), (8, 13))
                ]
                raw[f"market-{a}-{style}"] = dict(
                    asset=a, style=style, windows=windows, execution="market", passed=accept
                )
        chosen = "market-runner-rule-linear"
        result = dict(
            calibration={"equity": dict(slope=1, calibration=30)}, status="可比较", selection=perf
        )
        dev = dict(pools={"market": pools}, choice=chosen, raw=raw, results={chosen: result})

        def audit(n):
            return {s: dict(matched_bars=n * 288, stale_with_trades=0) for s in SYMBOLS.values()}

        history = dict(
            version=5,
            model_id=key,
            plan=policy.PLAN,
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
        blind = dict(
            model_id=key,
            start=END + DAY,
            end=END + 4 * DAY,
            source_conflicts=0,
            audit=audit(3),
            metrics=perf,
        )
        bundle = dict(model=model, model_id=key, history=history, blind=blind)
        with tempfile.TemporaryDirectory() as temp, patch(
            "btc_event_bot.v4_release.time.time", return_value=END + 5 * DAY
        ):
            path = Path(temp) / "fake.sqlite3"
            original = path.with_suffix(".okx72.sqlite3")
            original.write_bytes(b"test-only-old-ledger")
            self.assertFalse(stage(path, dict(bundle, blind=dict(blind, metrics=dict(perf, net=-1)))))
            self.assertFalse(
                stage(path, dict(bundle, history=dict(history, overall=dict(perf, trades=299))))
            )
            raw["market-equity-0"]["windows"][0]["gross"] = -10
            self.assertFalse(approved(bundle))
            raw["market-equity-0"]["windows"][0]["gross"] = 1
            self.assertFalse(path.with_suffix(".v3-approved.json").exists())
            self.assertTrue(stage(path, bundle))
            saved = json.loads(path.with_suffix(".v3-approved.json").read_text())
            paper = approved_trial(path, saved)
            with closing(paper.connect()) as db:
                paper.step(db, [], END + 5 * DAY)
            self.assertEqual(paper.state()["strategy"], "V5")
            self.assertEqual(paper.state()["balance"], 1000.0)
            self.assertEqual(original.read_bytes(), b"test-only-old-ledger")
            with self.assertRaises(FileExistsError):
                stage(path, bundle)
