"""Data, split and reproduction checks for the V22 audit and unseen 2019 cache."""

import hashlib
import json
import unittest
from collections import Counter
from pathlib import Path

from . import validate_binance_v22 as audit

OUT = Path(__file__).parent / "output"


class V22Data(unittest.TestCase):
    def test_2018_2019_spot_cache_is_checksum_verified_and_spot_only(self):
        root = audit.V22_CACHE / "spot"
        if not root.exists():
            self.skipTest("2018-2019 spot cache not downloaded")
        months = [f"{y}-{m:02d}" for y in (2018, 2019) for m in range(1, 13)]
        for label in months:
            z, sha = root / (label + ".zip"), root / (label + ".sha")
            self.assertTrue(z.exists() and sha.exists(), label)
            raw = z.read_bytes()
            self.assertEqual(
                sha.read_text().split(), [hashlib.sha256(raw).hexdigest(), f"BTCUSDT-1m-{label}.zip"], label
            )
        self.assertEqual(len(list(root.glob("*.zip"))), 24)
        # No 2019 index files were created or claimed: the index archive starts 2020-01.
        self.assertFalse((audit.V22_CACHE / "index").exists())
        self.assertFalse(list(audit.V22_CACHE.rglob("index*2019*")))

    def test_futures_index_starts_in_2020_not_2019(self):
        index = audit.V21_CACHE / "older" / "index"
        if not index.exists():
            self.skipTest("V21 index cache not available")
        self.assertTrue((index / "2020-01.zip").exists())
        self.assertFalse(list(index.glob("2019-*.zip")))

    def test_2019_spot_month_parses_in_order(self):
        root = audit.V22_CACHE
        if not (root / "spot" / "2019-01.zip").exists():
            self.skipTest("2019 cache not downloaded")
        coverage = Counter()
        rows = list(audit.monthly([root], "spot", "2019-01", coverage))
        self.assertGreater(len(rows), 40_000)
        self.assertEqual(rows[0][0], audit.timestamp("2019-01-01"))
        self.assertEqual(rows[-1][0], audit.timestamp("2019-02-01") - 60)
        self.assertTrue(all(b[0] - a[0] == 60 for a, b in zip(rows, rows[1:])))

    def test_periods_never_train_or_test_on_2019_outside_unseen(self):
        self.assertEqual(audit.PERIODS["main"]["begin"], 2022)
        self.assertEqual(audit.PERIODS["replication"]["begin"], 2020)
        self.assertFalse(audit.PERIODS["main"]["proxy"])
        self.assertFalse(audit.PERIODS["replication"]["proxy"])
        self.assertEqual(audit.PERIODS["unseen"]["begin"], 2018)
        self.assertEqual((audit.PERIODS["unseen"]["first"], audit.PERIODS["unseen"]["stop"]), (2019, 2020))
        self.assertTrue(audit.PERIODS["unseen"]["proxy"])

    def test_replication_exactly_reproduces_v21_baselines(self):
        for period, v21_name, ours in (
            ("replication", "replication", "Binance-V22-replication.json"),
            ("main", "audit", "Binance-V22-audit.json"),
        ):
            ours_path = OUT / ours
            v21_path = OUT / f"Binance-V21-{v21_name}.json"
            if not ours_path.exists() or not v21_path.exists():
                self.skipTest(f"outputs missing for {period}")
            new = json.loads(ours_path.read_text())
            old = json.loads(v21_path.read_text())
            for arm, key in (("original", "base"), ("v21", "candidate")):
                a, b = new["arms"][arm], old["expanding"][key]
                for field in ("samples", "hits", "accuracy", "net", "loss", "drawdown", "stress"):
                    self.assertEqual(a[field], b[field], f"{period} {arm} {field}")
            self.assertEqual(new["coverage"], old["coverage"])
            self.assertEqual(new["extremes"], old["extremes"])

    def test_unseen_result_is_explicitly_a_spot_proxy(self):
        path = OUT / "Binance-V22-unseen.json"
        if not path.exists():
            self.skipTest("unseen result not generated")
        result = json.loads(path.read_text())
        self.assertEqual(result["settlement"], "spot_open_proxy_not_index")
        self.assertIn("spot", result["approximation"].lower())
        self.assertIn("not an index", result["approximation"])
        self.assertEqual((result["first"], result["stop"]), (2019, 2020))
        self.assertEqual(result["embargo"], 1800)
        self.assertGreater(result["extremes"], 0)
        self.assertTrue(result["coverage"]["slots"] > 0)
        self.assertTrue(all(k in result["arms"] for k in ("original", "v21", "v22_primary")))
        self.assertTrue(result["primary"]["passed"])

    def test_summary_matches_frozen_opportunity_gate(self):
        path = OUT / "Binance-V22-summary.json"
        if not path.exists():
            self.skipTest("summary not generated")
        summary = json.loads(path.read_text())
        self.assertEqual(summary["primary"], "v22_primary")
        self.assertEqual(set(summary["periods"]), {"main", "replication", "unseen"})
        primary = summary["arms"]["v22_primary"]
        self.assertGreater(primary["entries"], primary["v21_entries"])
        self.assertTrue(primary["all_gates"])
        self.assertTrue(summary["passed"])
        # every per-period primary gate is recorded and true
        for name, period in summary["periods"].items():
            self.assertTrue(all(period["gates"]["v22_primary"].values()), name)
            self.assertTrue(period["primary"]["passed"], name)
        self.assertEqual(
            primary["entries"],
            sum(summary["arms"]["v22_primary"]["per_period"][n]["entries"] for n in summary["periods"]),
        )


if __name__ == "__main__":
    unittest.main()
