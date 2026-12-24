import ast
import hashlib
import json
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from . import gate_model_lab as lab
from . import gate_twap
from .storage import DEFAULT_GATE_DB

REPORT = Path(lab.__file__).with_name("output") / "GATE-MODEL-REVIEW.md"


def fake_samples():
    base = 1_000_000
    out = []
    for i in range(8):
        at = base + i * 300 + 5
        out.append(SimpleNamespace(name=i, quote=SimpleNamespace(start=base + i * 300, at=at),
                                   settled_at=at + 300, actual="up" if i % 2 else "down"))
    return out


def book_payload(at, up_sizes, down_sizes, stamp=None):
    def side(sizes):
        return {"book_at_ms": (at if stamp is None else stamp) * 1000,
                "asks": [[str(0.4 + i * 0.01), str(size)] for i, size in enumerate(sizes)]}

    return json.dumps({"sides": {"up": side(up_sizes), "down": side(down_sizes)}})


class SplitAuditTest(unittest.TestCase):
    def test_split_is_causal_and_drops_labels_not_known_at_boundary(self):
        training, calibration, holdout, audit = lab.split_samples(fake_samples())
        self.assertEqual([s.name for s in training], [0, 1, 2])
        self.assertEqual([s.name for s in calibration], [4])
        self.assertEqual([s.name for s in holdout], [6, 7])
        self.assertEqual(audit["dropped_from_training"], 1)   # index 3 settles exactly at boundary
        self.assertEqual(audit["dropped_from_calibration"], 1)  # index 5 settles exactly at boundary
        self.assertTrue(audit["strictly_causal"])
        self.assertTrue(audit["training_labels_before_calibration"])
        self.assertTrue(audit["calibration_labels_before_holdout"])
        self.assertFalse(audit["holdout_used_for_fit_or_selection"])

    def test_holdout_is_disjoint_and_changing_holdout_does_not_change_fit_segments(self):
        samples = fake_samples()
        tr_before, cal_before, ho_before, _ = lab.split_samples(samples)
        samples[-1].actual = "down"
        samples[-2].actual = "up"
        tr_after, cal_after, ho_after, _ = lab.split_samples(samples)
        self.assertEqual([s.name for s in tr_before], [s.name for s in tr_after])
        self.assertEqual([s.name for s in cal_before], [s.name for s in cal_after])
        self.assertEqual([s.name for s in ho_before], [s.name for s in ho_after])
        self.assertTrue({s.name for s in tr_before + cal_before}.isdisjoint({s.name for s in ho_after}))

    def test_too_few_samples_are_rejected(self):
        with self.assertRaises(ValueError):
            lab.split_samples(fake_samples()[:3])


class MetricsTest(unittest.TestCase):
    def test_brier_log_loss_and_hits(self):
        probs, outcomes = [0.8, 0.2, 0.5, 0.5], [1.0, 1.0, 1.0, 0.0]
        self.assertAlmostEqual(lab.brier(probs, outcomes), 0.295, places=12)
        expected_ll = -(math.log(0.8) + math.log(0.2) + 2 * math.log(0.5)) / 4
        self.assertAlmostEqual(lab.log_loss(probs, outcomes), expected_ll, places=12)
        self.assertEqual(lab.hit_count(probs, outcomes), 1)  # 0.5 is an abstention, not a hit

    def test_probability_metrics_report_market_delta_and_abstentions(self):
        probs, outcomes = [0.8, 0.2, 0.5, 0.5], [1.0, 1.0, 1.0, 0.0]
        same = lab.probability_metrics(probs, outcomes, market_probs=probs)
        self.assertEqual(same["samples"], 4)
        self.assertEqual(same["hits"], 1)
        self.assertEqual(same["abstain"], 2)
        self.assertEqual(same["delta_brier_vs_market"], 0.0)
        self.assertIsNone(same["z_vs_market"])
        better = lab.probability_metrics([0.9, 0.9, 0.9, 0.1], outcomes, market_probs=probs)
        self.assertLess(better["delta_brier_vs_market"], 0)
        self.assertLess(better["z_vs_market"], 0)

    def test_calibration_bins_and_ece(self):
        bins = lab.calibration_bins([0.2, 0.4, 0.5, 0.6, 0.8], [0.0, 0.0, 1.0, 1.0, 1.0])
        self.assertEqual([b["samples"] for b in bins], [1, 1, 1, 1, 1])
        self.assertEqual([round(b["observed"], 3) for b in bins], [0.0, 0.0, 1.0, 1.0, 1.0])
        self.assertAlmostEqual(lab.expected_calibration_error(bins, 5), 0.34, places=12)

    def test_shrink_probability_interpolates_in_logit_space(self):
        market, original = 0.7, 0.9
        self.assertAlmostEqual(lab.shrink_probability(market, original, 0), market)
        self.assertAlmostEqual(lab.shrink_probability(market, original, 1), original)
        expected = lab._sigmoid((lab._logit(market) + lab._logit(original)) / 2)
        self.assertAlmostEqual(lab.shrink_probability(market, original, 0.5), expected, places=12)
        self.assertTrue(market < lab.shrink_probability(market, original, 0.5) < original)

    def test_book_imbalance_depth_weighting_and_staleness(self):
        at = 1000
        payload = book_payload(at, [10, 5], [5])  # up=12.5, down=5
        self.assertAlmostEqual(lab.book_imbalance(payload, at), -7.5 / 17.5, places=10)
        reversed_payload = book_payload(at, [5], [10, 5])
        self.assertAlmostEqual(lab.book_imbalance(reversed_payload, at), 7.5 / 17.5, places=10)
        self.assertIsNone(lab.book_imbalance(book_payload(at, [5], [5], stamp=at - 11), at))  # stale
        self.assertIsNotNone(lab.book_imbalance(book_payload(at, [5], [5], stamp=at - 9), at))  # inside -10s
        self.assertIsNone(lab.book_imbalance(None, at))
        self.assertIsNone(lab.book_imbalance("{not json", at))
        self.assertIsNone(lab.book_imbalance(json.dumps({"sides": {}}), at))


class ReadOnlyAndNetworkTest(unittest.TestCase):
    def test_connect_readonly_blocks_writes_and_keeps_file_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "probe.sqlite3"
            raw = sqlite3.connect(path)
            raw.execute("CREATE TABLE t (x INTEGER)")
            raw.execute("INSERT INTO t VALUES (1)")
            raw.commit()
            raw.close()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            db = lab.connect_readonly(path)
            try:
                self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT x FROM t").fetchone()[0], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("INSERT INTO t VALUES (2)")
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("CREATE TABLE other (y)")
            finally:
                db.close()
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)

    def test_default_db_is_opened_read_only(self):
        if not DEFAULT_GATE_DB.exists():
            self.skipTest("Gate DB not present")
        db = lab.connect_readonly(DEFAULT_GATE_DB)
        try:
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertGreater(db.execute("SELECT count(*) FROM rounds").fetchone()[0], 0)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("INSERT INTO rounds (start, target) VALUES (1, '1')")
        finally:
            db.close()

    def test_module_has_no_network_imports_or_write_sql(self):
        source = Path(lab.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertTrue(imported.isdisjoint({"urllib", "requests", "http", "socket", "httpx", "aiohttp"}))
        self.assertNotIn("urlopen", source)
        self.assertIn("mode=ro", source)
        upper = source.upper()
        for token in ("INSERT INTO", "UPDATE ", "DELETE FROM", "CREATE TABLE", "DROP TABLE", "ALTER TABLE"):
            self.assertNotIn(token, upper)


class ConclusionAndReportTest(unittest.TestCase):
    def test_report_is_concise_and_discloses_limits_and_thresholds(self):
        self.assertTrue(REPORT.is_file(), "GATE-MODEL-REVIEW.md is a deliverable")
        text = REPORT.read_text(encoding="utf-8")
        self.assertLessEqual(len(text.splitlines()), 200)
        for token in ("探索", "不能作为上线依据", "60%", "40", "shadow", "market_twap", "不放宽"):
            self.assertIn(token, text)
        for number in ("0.24592", "0.23374", "0.19611", "0.21059", "0.19642"):
            self.assertIn(number, text)

    def test_pre_registered_changes_and_unrelaxed_gates_are_declared(self):
        self.assertEqual(lab.CHANGES, ("market_twap", "shrink50", "market_twap_book"))
        self.assertEqual(lab.SNAPSHOT_AS_OF, 1798086300)
        self.assertEqual(gate_twap.TARGET, 0.60)
        self.assertEqual(gate_twap.MIN_SAMPLES, 40)
        self.assertEqual(gate_twap.MIN_EDGE, 0.02)
        self.assertEqual(lab.TARGET, 0.60)
        self.assertEqual(lab.MIN_SAMPLES, 40)


@unittest.skipUnless(DEFAULT_GATE_DB.exists(), "Gate DB not present")
class SnapshotReplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = lab.run_lab(DEFAULT_GATE_DB, lab.SNAPSHOT_AS_OF, with_shadow=True)

    def test_snapshot_counts_and_causal_audit(self):
        self.assertTrue(self.result["meta"]["read_only"])
        self.assertFalse(self.result["meta"]["network"])
        self.assertEqual(self.result["meta"]["as_of"], lab.SNAPSHOT_AS_OF)
        expected = {"open": (3526, 1762, 880, 882, 1, 1), "middle": (3600, 1800, 900, 900, 0, 0)}
        for stage, values in expected.items():
            item = self.result["stages"][stage]
            audit = item["audit"]
            got = (audit["total"], audit["training"], audit["calibration"], audit["holdout"],
                   audit["dropped_from_training"], audit["dropped_from_calibration"])
            self.assertEqual(got, values)
            self.assertTrue(audit["strictly_causal"])
            self.assertFalse(audit["holdout_used_for_fit_or_selection"])
            self.assertTrue(item["reproduces_existing_gate"])

    def test_existing_gate_report_is_reproduced_on_the_pinned_snapshot(self):
        open_gate = self.result["stages"]["open"]["existing_gate"]
        middle_gate = self.result["stages"]["middle"]["existing_gate"]
        self.assertEqual((open_gate["model_kind"], open_gate["hits"]), ("original", 529))
        self.assertAlmostEqual(open_gate["model_brier"], 0.24592009, places=6)
        self.assertAlmostEqual(open_gate["market_brier"], 0.23373773, places=6)
        self.assertEqual((middle_gate["model_kind"], middle_gate["hits"], middle_gate["original_hits"]),
                         ("time_scaled", 609, 619))
        self.assertAlmostEqual(middle_gate["model_brier"], 0.21058707, places=6)
        self.assertAlmostEqual(middle_gate["market_brier"], 0.19642258, places=6)
        for stage in ("open", "middle"):
            for side in ("up", "down"):
                self.assertFalse(self.result["stages"][stage]["existing_gate"]["directions"][side]["qualified"])

    def test_experiment_metrics_and_entries(self):
        open_metrics = self.result["stages"]["open"]["holdout_metrics"]
        middle_metrics = self.result["stages"]["middle"]["holdout_metrics"]
        self.assertAlmostEqual(open_metrics["market"]["brier"], 0.23373773, places=6)
        self.assertAlmostEqual(middle_metrics["market"]["brier"], 0.19642258, places=6)
        self.assertAlmostEqual(open_metrics["current"]["brier"], 0.24592009, places=6)
        self.assertAlmostEqual(middle_metrics["current"]["brier"], 0.21058707, places=6)
        self.assertGreater(open_metrics["current"]["brier"], open_metrics["market"]["brier"])
        self.assertGreater(middle_metrics["current"]["brier"], middle_metrics["market"]["brier"])
        self.assertLess(open_metrics["market_twap"]["brier"], open_metrics["market"]["brier"])
        self.assertLess(middle_metrics["market_twap"]["brier"], middle_metrics["market"]["brier"])
        self.assertGreater(middle_metrics["market_twap"]["z_vs_market"], -1.96)  # not significant
        self.assertGreater(open_metrics["market_twap"]["z_vs_market"], -1.96)
        self.assertEqual(self.result["stages"]["open"]["existing_gate"]["directions"]["up"]["samples"], 0)
        middle_up = self.result["stages"]["middle"]["entries"]["current"]["up"]["holdout"]
        middle_down = self.result["stages"]["middle"]["entries"]["current"]["down"]["holdout"]
        self.assertEqual((middle_up["samples"], middle_up["hits"]), (24, 13))
        self.assertEqual((middle_down["samples"], middle_down["hits"]), (10, 3))
        for stage in ("open", "middle"):
            for cid in lab.CANDIDATES:
                for side in ("up", "down"):
                    self.assertFalse(self.result["stages"][stage]["entries"][cid][side]["qualified"])

    def test_conclusion_discloses_exploratory_status_and_unchanged_gates(self):
        conclusion = self.result["conclusion"]
        self.assertTrue(conclusion["exploratory"])
        self.assertFalse(conclusion["production_ready"])
        self.assertFalse(conclusion["live_gate_changed"])
        self.assertFalse(conclusion["thresholds_relaxed"])
        self.assertFalse(conclusion["any_candidate_qualified"])
        self.assertEqual(conclusion["thresholds"]["target"], 0.60)
        self.assertEqual(conclusion["thresholds"]["min_samples"], 40)
        self.assertEqual(conclusion["thresholds"]["min_edge"], 0.02)
        self.assertEqual(conclusion["thresholds"]["price_caps"], list(gate_twap.PRICE_CAPS))
        self.assertEqual(conclusion["thresholds"]["cutoffs"], list(gate_twap.CUTOFFS))
        self.assertIn("shadow", conclusion["next_step"])
        self.assertIn("不能作为上线依据", conclusion["caveat"])
        shadow = self.result["shadow"]
        for key in ("book_path", "price_v2", "calibration", "spot_flow"):
            self.assertFalse(shadow[key]["passed"], f"{key} unexpectedly passed")


if __name__ == "__main__":
    unittest.main()
