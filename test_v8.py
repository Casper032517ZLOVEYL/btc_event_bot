"""Synthetic tests, including positive and negative V8 paper release paths."""

from dataclasses import replace
from types import SimpleNamespace
import json
import tempfile
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from .test_v4_batch import S
from .v4_frozen import forecast, identity
from .v4_release import approved, stage
from .v3_live import monitor_for, approved_trial
from .v34_data import DAY, END
from . import v8_policy as p, v8_gate as gate, v6_policy

try:
    from . import v8_study as study, v8_batch as batch
except ModuleNotFoundError as exc:
    if exc.name not in ("numpy", "sklearn", "lightgbm", "catboost", "graphviz"):
        raise
    study = None


def metric(n=30):
    base = dict(
        trades=n,
        clusters=n,
        net=n,
        avg_net=1,
        stress_net=3,
        stress_trades=n,
        flags={},
        stress_flags={},
        drawdown=0.02,
        stress_dd=0.03,
        pf=2,
        win_rate=0.6,
        wins=int(0.6 * n),
        payoff=2,
    )
    return dict(base, reference=dict(base, net=2, avg_net=0.04))


def head():
    linear = dict(width=6, mean=[0.0] * 6, weights=[0.0] * 6, bias=1.0)
    return dict(
        train=120,
        calibration=40,
        prob_slope=1.0,
        prob_bias=0.0,
        slope=1.0,
        offset=0.0,
        break_even=0.5,
        brier=0.2,
        lo=[-1.0] * 6,
        hi=[1.0] * 6,
        win=linear,
        net=linear,
    )


def records():
    return [
        dict(at=END - 9 * DAY + i * 21600, closed=END - 9 * DAY + i * 21600 + 60, net=1) for i in range(30)
    ]


def bundle():
    def audit(n):
        return {
            s: dict(matched_bars=n * 288, seconds=n * DAY, stale_with_trades=0)
            for s in gate.SYMBOLS.values()
        }

    model = dict(
        version=8,
        features=list(p.FEATURES),
        factors=list(p.FACTORS),
        plan=p.PLAN,
        tier_id=p.TIER_ID,
        execution="market",
        mode=p.MODE,
        cutoff=END - 9 * DAY,
        pools={"equity-long": [0]},
        models={"equity-long": head()},
    )
    key = identity(model)
    start = END + DAY
    results = {}
    for ex in p.EXECUTIONS:
        raw = {}
        for g in p.GROUPS:
            for i in range(3):
                net = 30 if ex == "market" and g == "equity-long" and i == 0 else -1
                raw[f"{g}-{i}"] = dict(
                    windows=[
                        dict(
                            metric(),
                            net=net,
                            start=gate.FIRST + j * 9 * DAY,
                            end=gate.FIRST + (j + 1) * 9 * DAY,
                        )
                        for j in range(3)
                    ]
                )
        results[ex] = dict(
            raw=raw, diagnostics={"equity-long": head()}, records=records(), metrics=metric(), model_id=key
        )
    history = dict(
        version=8,
        preview=False,
        first=gate.FIRST,
        end=END,
        plan=p.PLAN,
        model_id=key,
        audit=audit(42),
        test_audit=audit(9),
        choice="market",
        results=results,
        frozen_at=END + 1,
        test_start=start,
        historical_passed=True,
        overall=metric(300),
        windows=[
            dict(
                start=start + i * DAY,
                end=start + (i + 3) * DAY,
                rolling=metric(),
                fixed=metric(),
                expanding=metric(),
            )
            for i in (0, 3, 6)
        ],
    )
    blind = dict(
        start=start + 9 * DAY, end=start + 12 * DAY, model_id=key, audit=audit(3), metrics=metric()
    )
    return dict(history=history, blind=blind, model=model, model_id=key)


class TestSignals(unittest.TestCase):
    def test_route_is_regime_specific(self):
        b = [[300 * i, 100, 102, 98, 100, 5] for i in range(15)]
        b[-1] = [4200, 100, 104, 99, 103, 8]
        self.assertEqual(p.route(b, 1, 1)[:2], (0, 1))
        self.assertIsNone(p.route(b, -1, 1))
        b[-1] = [4200, 100, 100.1, 98.1, 99, 5]
        self.assertEqual(p.route(b, -1, 1)[:2], (1, -1))
        b[-1] = [4200, 98.4, 99.5, 98, 99, 5]
        self.assertEqual(p.route(b, 0, 1)[:2], (2, 1))
        self.assertIsNone(p.route(b, 2, 1))

    def test_paper_and_replay_use_same_rules(self):
        self.assertIs(monitor_for({"version": 8}).build, p.context)
        self.assertIs(p.sizing, v6_policy.sizing)
        self.assertIs(p.open_position, v6_policy.open_position)

    def test_forecast_direction_and_calibration(self):
        model = bundle()["model"]
        self.assertTrue(forecast(model, S)["allowed"])
        self.assertIsNone(forecast(model, replace(S, side=-1)))
        self.assertIsNone(forecast(model, replace(S, symbol="BTC")))
        m = model["models"]["equity-long"]
        m["break_even"] = 0.85
        self.assertFalse(forecast(model, S)["allowed"])
        m.update(break_even=0.45, offset=-2)
        self.assertFalse(forecast(model, S)["allowed"])
        m.update(offset=2, net=dict(m["net"], bias=-1))
        self.assertFalse(forecast(model, S)["allowed"])

    def test_raw_net_and_stress_required(self):
        self.assertFalse(gate.raw_issues([metric()] * 3))
        for change in (
            dict(net=-1),
            dict(stress_net=-1),
            dict(trades=19),
            dict(clusters=13),
            dict(drawdown=0.08),
            dict(flags={"gap": 1}),
        ):
            self.assertTrue(gate.raw_issues([dict(metric(), **change)] * 3))
        self.assertTrue(gate.raw_issues([dict(metric(), net=k) for k in (100, -4, 3)]))

    def test_sparse_winner_rejected(self):
        self.assertTrue(gate.selected(metric(), records(), END - 9 * DAY, END))
        self.assertFalse(gate.selected(metric(3), records()[:3], END - 9 * DAY, END))
        self.assertFalse(gate.selected(metric(), records()[:1] * 30, END - 9 * DAY, END))
        self.assertFalse(gate.selected(dict(metric(), clusters=19), records(), END - 9 * DAY, END))

    def test_release_requires_each_stage(self):
        b = bundle()
        self.assertFalse(gate.approved(b, b["blind"]["end"] - 1))
        for change in (
            lambda b: b["history"].update(preview=True),
            lambda b: b["history"]["overall"].update(trades=299),
            lambda b: b["history"]["windows"][0]["rolling"].update(stress_net=-1),
            lambda b: b["model"].update(mode="hold120"),
            lambda b: b["blind"]["metrics"].update(flags={"possible_liquidation": 1}),
            lambda b: b["history"]["results"]["market"]["diagnostics"]["equity-long"].update(train=10),
        ):
            b = bundle()
            change(b)
            self.assertFalse(gate.approved(b, END + 20 * DAY))

    @patch("btc_event_bot.v4_release.time.time", return_value=END + 20 * DAY)
    def test_paper_only_isolated_ledger(self, clock):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "demo.sqlite3"
            path.write_bytes(b"original")
            b = bundle()
            b["history"]["historical_passed"] = False
            self.assertFalse(stage(path, b))
            self.assertEqual(len(list(path.parent.iterdir())), 1)
            b["history"]["historical_passed"] = True
            self.assertTrue(stage(path, b))
            paper = approved_trial(path, b)
            self.assertEqual(paper.principal, 1000)
            self.assertIs(paper.engine, v6_policy)
            self.assertEqual(path.read_bytes(), b"original")
            with self.assertRaises(FileExistsError):
                stage(path, b)


@unittest.skipIf(study is None, "Research dependencies unavailable")
class TestStudy(unittest.TestCase):
    def event(self, i):
        f = list(S.features)
        f[p.FIELDS[0]] = x = 1 if i % 2 else -1
        s = replace(S, at=i * 2100, features=tuple(f))
        return SimpleNamespace(s=s, outcomes={("market", p.MODE): (x, 1.0, 0.5)})

    def test_purge_and_duplicates(self):
        e = self.event(1)
        self.assertFalse(study.partition([e], 0, e.s.at + 1800))
        self.assertEqual(len(study.independent([e, e], "market", [0], "equity-long")), 1)
        with self.assertRaises(ValueError):
            study.fit([e], [], "market", {}, e.s.at + 100)

    def test_fit_disjoint_positive_control(self):
        rows = [self.event(i) for i in range(160)]
        model, diag = study.fit(rows[:120], rows[120:], "market", {"equity-long": [0]}, 160 * 2100)
        self.assertTrue(gate.qualified(diag["equity-long"]))
        loaded = json.loads(json.dumps(model, allow_nan=False))
        self.assertTrue(forecast(loaded, rows[1].s)["allowed"])
        self.assertFalse(forecast(loaded, rows[0].s)["allowed"])
        for tr, ca in [(119, 40), (120, 39)]:
            self.assertIsNone(study.fit_one(rows[:tr], rows[120 : 120 + ca], "market")[0])
        with self.assertRaises(ValueError):
            study.fit_one(rows[:120], rows[119:], "market")

    def test_study_is_locked(self):
        batch.verify_plan()
        with self.assertRaises(ValueError):
            study.development(END)
        with self.assertRaises(ValueError):
            batch.archive(int(time.time()), 9)

    def test_rolling_splits_observe_only_completed_days(self):
        b = bundle()
        h = b["history"]
        start = h["test_start"]

        def events(at, n):
            return [SimpleNamespace(s=replace(S, at=at + d * DAY + 300)) for d in range(n)]

        past = events(gate.FIRST, 42)
        future = events(start, 9)
        splits = []

        def refit(tr, ca, execution, pools, left):
            self.assertTrue(max(row.s.at for row in tr) + 1800 < min(row.s.at for row in ca))
            self.assertTrue(max(row.s.at for row in ca) + 1800 < left)
            splits.append((len(tr), len(ca)))
            return b["model"], {}

        with (
            patch.object(batch, "save"),
            patch.object(batch, "archive", return_value=(future, h["test_audit"])),
            patch.object(batch, "generate", return_value=(past, h["audit"])),
            patch.object(study, "fit", side_effect=refit),
            patch.object(study, "evaluate", return_value=(metric(300), [])),
        ):
            batch.validate(h, b["model"])
        self.assertEqual(splits, [(39, 6), (27, 6), (42, 6), (27, 6)])
        self.assertEqual(h["stage"], "needs_blind")

    def test_rejected_batch_cannot_activate_or_retrain(self):
        with tempfile.TemporaryDirectory() as root:
            report = Path(root) / "rejected.json"
            report.write_text(json.dumps(dict(plan=p.PLAN, preview=False, stage="rejected_in_selection")))
            with (
                patch.object(batch, "REPORT", report),
                patch.object(batch, "preview"),
                patch.object(batch, "progress"),
                patch.object(batch, "publish"),
                patch.object(study, "development") as train,
                patch.object(batch, "activate") as activate,
            ):
                self.assertEqual(batch.process(True), "rejected_in_selection")
                train.assert_not_called()
                activate.assert_not_called()
