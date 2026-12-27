"""Tests for the V20 experiment: metrics, paired bootstrap, fitting and leakage."""

import json
import unittest
from pathlib import Path

import numpy as np

from . import binance_v20_data as v20
from . import validate_binance_v20 as study


class ScoreTests(unittest.TestCase):
    def test_metrics_counts_half_probability_as_miss(self):
        result = study.metrics([0.6, 0.4, 0.5, 0.5], [1, 1, 0, 1])
        self.assertEqual(result["samples"], 4)
        self.assertEqual(result["hits"], 1)
        self.assertAlmostEqual(result["accuracy"], 0.25)
        self.assertAlmostEqual(result["brier"], (0.16 + 0.36 + 0.25 + 0.25) / 4)
        self.assertTrue(np.isfinite(result["log_loss"]))
        empty = study.metrics([], [])
        self.assertEqual(empty["samples"], 0)
        self.assertIsNone(empty["accuracy"])

    def test_paired_signs_and_counts(self):
        day0, day1 = 1_796_083_200, 1_796_083_200 + 86_400
        times = np.array([day0, day0 + 60, day0 + 120, day1, day1 + 60, day1 + 120])
        labels = np.array([1, 0, 1, 1, 0, 1])
        reference = np.full(6, 0.5)  # every 0.5 counts as a miss
        candidate = np.array([0.9, 0.1, 0.9, 0.9, 0.1, 0.9])
        result = study.paired(times, labels, reference, candidate)
        self.assertEqual(result["samples"], 6)
        self.assertEqual(result["utc_days"], 2)
        self.assertAlmostEqual(result["delta_accuracy"], 1.0)
        self.assertGreater(result["delta_accuracy_ci95"][0], 0.0)
        self.assertEqual((result["changed"], result["gained"], result["lost"]), (6, 6, 0))
        self.assertGreater(result["delta_brier"], 0.0)
        self.assertGreater(result["delta_brier_ci95"][0], 0.0)
        # Identical predictors must give an exact zero delta.
        same = study.paired(times, labels, candidate, candidate)
        self.assertEqual(same["delta_accuracy"], 0.0)
        self.assertEqual(same["delta_brier"], 0.0)
        self.assertEqual(same["changed"], 0)
        self.assertEqual(same["delta_accuracy_ci95"], [0.0, 0.0])
        # Swapping candidate and reference flips the sign of the accuracy delta.
        flipped = study.paired(times, labels, candidate, reference)
        self.assertAlmostEqual(flipped["delta_accuracy"], -1.0)
        self.assertEqual((flipped["gained"], flipped["lost"]), (0, 6))
        # Deterministic bootstrap.
        self.assertEqual(study.paired(times, labels, reference, candidate), result)


class ModelTests(unittest.TestCase):
    def test_frozen_linear_uses_intercept_and_weights(self):
        model = study.FrozenLinear([0.0, 1.0])
        probabilities = model.predict([[0.0], [1.0]])
        self.assertAlmostEqual(probabilities[0], 0.5)
        self.assertAlmostEqual(probabilities[1], 1 / (1 + np.exp(-1.0)))
        with self.assertRaises(ValueError):
            model.predict([[0.0, 1.0]])
        with self.assertRaises(ValueError):
            study.FrozenLinear([0.0])

    def test_logistic_and_hgb_fit_linearly_separable_data(self):
        rng = np.random.default_rng(7)
        negative = rng.normal(-1.0, 0.3, size=(250, 3))
        positive = rng.normal(1.0, 0.3, size=(250, 3))
        X = np.vstack([negative, positive])
        y = np.array([0.0] * 250 + [1.0] * 250)
        logistic = study.fit_logistic(X, y, C=1.0, fit_intercept=True, standardize=True)
        probabilities = logistic(X)
        self.assertTrue(np.all((probabilities >= 0) & (probabilities <= 1)))
        self.assertGreater(float(((probabilities > 0.5) == y).mean()), 0.9)
        self.assertEqual(len(logistic.weights), 4)
        hgb = study.fit_hgb(X, y)
        hgb_probabilities = hgb(X)
        self.assertTrue(np.all((hgb_probabilities >= 0) & (hgb_probabilities <= 1)))
        self.assertGreater(float(((hgb_probabilities > 0.5) == y).mean()), 0.9)

    def test_fixed_hyperparameters_are_not_tuned_on_validation(self):
        self.assertEqual(study.HGB_PARAMS["loss"], "log_loss")
        self.assertEqual(study.HGB_PARAMS["early_stopping"], False)
        self.assertEqual(study.HGB_PARAMS["random_state"], 20261227)
        self.assertEqual(sorted(study.LOGREG_SPECS), ["all_lr_std", "index_lr_refit", "spot_index_lr_refit", "spot_index_lr_std"])
        self.assertEqual(len(v20.NEW_FEATURES), 32)
        self.assertEqual(sum(len(group) for group in v20.FEATURE_GROUPS.values()), 32)
        self.assertEqual(len(v20.PRICE_FEATURES), 15)

    def test_matrix_and_set_selection(self):
        def row(start, loc, price=True, label=1):
            return dict(index=tuple(range(7)), price=tuple([0.0] * 7 + [loc] + [0.0] * 7) if price else None,
                        new=tuple(range(32)), start=start, label=label)

        rows = [row(0, 0.0), row(60, -0.9), row(120, 0.9, price=False), row(180, 0.5)]
        priced = [rows[0], rows[1], rows[3]]
        self.assertEqual(study._matrix(rows, "index7").shape, (4, 7))
        self.assertEqual(study._matrix(rows, "new").shape, (4, 32))
        self.assertEqual(study._matrix(priced, "price15").shape, (3, 15))
        self.assertEqual(study._matrix(priced, "price_new").shape, (3, 47))
        self.assertEqual([r["start"] for r in study._set_rows(rows, rows[:2], "full")], [0, 60, 120, 180])
        self.assertEqual([r["start"] for r in study._set_rows(rows, rows[:2], "full_price")], [0, 60, 180])
        self.assertEqual([r["start"] for r in study._set_rows(rows, rows[:2], "common")], [0, 60])
        self.assertEqual([r["start"] for r in study._set_rows(rows, rows[:2], "extreme")], [60])


class ReportTests(unittest.TestCase):
    def test_report_json_schema_and_line_budget(self):
        json_path = study.OUTPUT_DIR / "Binance-V20-feature-study.json"
        md_path = study.OUTPUT_DIR / "Binance-V20-feature-study.md"
        if not json_path.is_file() or not md_path.is_file():
            self.skipTest("V20 report not generated yet")
        results = json.loads(json_path.read_text())
        for kind in (v20.GRID_ENTRY, v20.GRID_PREDICT):
            grid = results["grids"][kind]
            self.assertIn("hgb_price_new", grid["sets"])
            self.assertIn("spot_index_frozen", grid["sets"])
            self.assertIn("hgb_price_new_vs_hgb_price", grid["paired"]["holdout"]["common"])
            self.assertIn("hgb_price_new_vs_hgb_price", grid["paired"]["holdout"]["extreme"])
            self.assertEqual(set(grid["samples"]), {"train", "dev", "holdout"})
            self.assertTrue(grid["importance"]["groups"])
        report = md_path.read_text()
        self.assertLessEqual(len(report.splitlines()), 200)
        self.assertLessEqual(len(study.render_markdown(results).splitlines()), 200)
        for phrase in ("未发现可信的稳定增益", "7.5m 入场网格", "3.5m 预测网格", "极值子集", "限制", "复现"):
            self.assertIn(phrase, report)
        self.assertIn("不构成盈利证据", report)
        self.assertNotIn("可上线盈利", report)

    def test_meta_documents_funding_and_macro_limitations(self):
        json_path = study.OUTPUT_DIR / "Binance-V20-feature-study.json"
        if not json_path.is_file():
            self.skipTest("V20 report not generated yet")
        meta = json.loads(json_path.read_text())["meta"]
        self.assertIn("404", meta["funding_proxy_note"])
        self.assertIn("proxy", meta["funding_proxy_note"])
        self.assertIn("DTWEXBGS", meta["macro_lag"])
        self.assertIn("half minute", meta["grid_note"])
        self.assertIn("no validation tuning", meta["fixed_models_note"])
        self.assertEqual(meta["split"]["dev"], ["2026-12-01", "2026-12-13"])
        self.assertEqual(meta["split"]["holdout"], ["2026-12-13", "2026-12-25"])
        self.assertEqual(meta["extreme_subset"].count("0.10"), 1)


class RealExperimentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (Path(v20.DEFAULT_CACHE) / "macro" / "SP500.csv").is_file():
            raise unittest.SkipTest("V20 cache not present")
        cls.data = v20.build_data()
        cls.weights, _ = v20.index_model_weights()
        cls.bounds = v20.split_bounds()
        cls.base = study.run_grid(cls.data, v20.GRID_ENTRY, cls.weights, use_mlp=False, verbose=False)

    def test_frozen_baseline_matches_independent_recompute(self):
        rows = v20.build_samples(self.data, v20.GRID_ENTRY, *self.bounds["holdout"])
        self.assertEqual(len(rows), self.base["samples"]["holdout"]["common"])
        frozen = study.FrozenLinear(self.weights)
        probabilities = frozen.predict(np.asarray([row["index"] for row in rows], dtype=float))
        labels = np.asarray([row["label"] for row in rows], dtype=float)
        expected = study.metrics(probabilities, labels)
        got = self.base["sets"]["index_frozen"]["holdout"]["common"]
        self.assertEqual(got["samples"], expected["samples"])
        self.assertAlmostEqual(got["accuracy"], expected["accuracy"], places=12)
        self.assertAlmostEqual(got["brier"], expected["brier"], places=12)

    def test_grid_structure_and_split_isolation(self):
        grid = self.base
        self.assertEqual(grid["samples"]["train"]["common"], 6136)
        self.assertEqual((grid["samples"]["dev"]["common"], grid["samples"]["holdout"]["common"]), (1148, 1150))
        self.assertEqual(grid["samples"]["dev"]["extreme"], 204)
        self.assertEqual(grid["samples"]["holdout"]["extreme"], 181)
        self.assertEqual(set(grid["weekly"]), {
            "dev 2026-12-01..2026-12-07", "dev 2026-12-07..2026-12-13",
            "holdout 2026-12-13..2026-12-20", "holdout 2026-12-20..2026-12-25",
        })
        self.assertEqual(sum(block["samples"] for block in grid["weekly"].values()),
                         grid["samples"]["dev"]["common"] + grid["samples"]["holdout"]["common"])
        for model, splits in grid["sets"].items():
            for split in ("dev", "holdout"):
                for set_name in ("common", "extreme"):
                    self.assertLessEqual(splits[split][set_name]["samples"], grid["samples"][split]["common"])
        for model in ("hgb_price_new", "hgb_new_only", "all_lr_std"):
            self.assertEqual(grid["sets"][model]["holdout"]["common"]["samples"], 1150)

    def test_training_ignores_holdout_prices_and_labels(self):
        # Change every index price from the holdout boundary onward.  Training
        # rows and dev rows (features and labels) are untouched, so any model
        # that never peeks at validation data must reproduce dev exactly.
        holdout_start = self.bounds["holdout"][0]
        prices = {minute: (value * (1.0 + 0.03 * np.sin(minute / 137.0)) if minute >= holdout_start else value)
                  for minute, value in self.data.prices.items()}
        mutated = v20.MarketData(
            prices=prices, spot=self.data.spot, premium=self.data.premium, funding=self.data.funding,
            metrics=self.data.metrics, eth=self.data.eth, macro=self.data.macro)
        other = study.run_grid(mutated, v20.GRID_ENTRY, self.weights, use_mlp=False, verbose=False)
        for model in ("index_frozen", "spot_index_frozen", "index_lr_refit", "spot_index_lr_refit",
                      "all_lr_std", "hgb_price", "hgb_price_new", "hgb_new_only"):
            for field in ("accuracy", "brier", "log_loss"):
                self.assertAlmostEqual(
                    self.base["sets"][model]["dev"]["common"][field],
                    other["sets"][model]["dev"]["common"][field], places=12,
                    msg=f"{model} dev {field} changed after mutating holdout prices")
        # Sanity: holdout labels really were affected by the mutation.
        base_labels = [r["label"] for r in v20.build_samples(self.data, v20.GRID_ENTRY, *self.bounds["holdout"])]
        mutated_labels = [r["label"] for r in v20.build_samples(mutated, v20.GRID_ENTRY, *self.bounds["holdout"])]
        self.assertNotEqual(base_labels, mutated_labels)
        self.assertNotEqual(self.base["sets"]["hgb_price_new"]["holdout"]["common"]["accuracy"],
                            other["sets"]["hgb_price_new"]["holdout"]["common"]["accuracy"])

    def test_cross_check_matches_existing_direction_report(self):
        result = study.cross_check(self.data, self.weights)
        self.assertEqual(result["samples"], 6894)
        self.assertEqual(result["index"]["samples"], 6894)
        reference_path = study.OUTPUT_DIR / "Binance-direction-2026-12-26.json"
        if reference_path.is_file():
            reference = json.loads(reference_path.read_text())["retrospective_and_new_day"]["2026-12-01"]
            self.assertAlmostEqual(result["index"]["accuracy"], reference["index"]["accuracy"], places=12)
            self.assertAlmostEqual(result["index"]["brier"], reference["index"]["brier"], places=12)
            self.assertAlmostEqual(result["spot_index"]["accuracy"], reference["expanding"]["accuracy"], places=12)
            self.assertAlmostEqual(result["spot_index"]["brier"], reference["expanding"]["brier"], places=12)
            self.assertEqual(result["existing_report"]["index"]["samples"], 6894)


if __name__ == "__main__":
    unittest.main()
