import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from . import gate_mt_shadow as shadow
from .gate_twap import GateHistory

T0 = 1800000000
FREEZE = T0 + 7200


def add_round(db, start, outcome=None, settled_at=None):
    db.execute("INSERT INTO rounds(start,target) VALUES(?,?)", (start, "100"))
    if outcome is not None:
        db.execute("UPDATE rounds SET official_outcome=?, settled_at=? WHERE start=?",
                   (outcome, settled_at, start))
    for offset, delta in ((5, 0.05), (65, -0.04)):
        twap = 100 + ((start // 300) % 7 - 3) * 0.07 + delta
        db.execute(
            "INSERT INTO quotes(start,at,twap,cost,up_payout,down_payout,source,up_available,down_available) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (start, start + offset, str(round(twap, 4)), "5", "7", "12", "gate-preview", 1, 1),
        )


class ShadowTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.gate = self.tmp / "btc-index.gate.sqlite3"
        self.shadow = shadow.shadow_path_for(self.gate)
        GateHistory(self.gate)
        with closing(sqlite3.connect(self.gate)) as db:
            for i in range(20):
                start = T0 + i * 300
                outcome = "up" if i % 2 else "down"
                add_round(db, start, outcome, start + 305)
            add_round(db, T0 + 7500)
            add_round(db, T0 + 7800)
            db.commit()
        self.before = hashlib.sha256(self.gate.read_bytes()).hexdigest()
        self.stat = self.gate.stat().st_mtime_ns

    def test_freezes_before_new_rounds_and_fills_outcomes_later(self):
        out = shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1000)
        self.assertEqual(out["inserted"], 4)
        report = shadow.report(self.shadow, self.gate, FREEZE)
        self.assertEqual(report["recorded_total"], 4)
        self.assertEqual(report["review_target"], shadow.REVIEW_ROUNDS)
        self.assertEqual(report["training_samples"], {"open": 20, "middle": 20})
        self.assertEqual(report["trained_through"],
                         {"open": T0 + 19 * 300 + 305, "middle": T0 + 19 * 300 + 305})
        for stage in ("open", "middle"):
            self.assertEqual(report["stages"][stage]["resolved"], 0)
            self.assertEqual(report["stages"][stage]["pending"], 2)
            self.assertEqual(report["stages"][stage]["quote_snapshots"], 2)
        with closing(sqlite3.connect(self.shadow)) as db:
            db.row_factory = sqlite3.Row
            first = db.execute("SELECT * FROM shadow WHERE stage='open' AND start=?",
                               (T0 + 7500,)).fetchone()
        self.assertIsNone(first[7])
        self.assertEqual(first["target"], "100")
        self.assertEqual(first["up_payout"], "7")
        self.assertEqual(first["down_payout"], "12")
        self.assertEqual(first["up_available"], 1)
        # A no-op refresh must not rewrite every existing row.
        noop = shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1500)
        self.assertEqual((noop["inserted"], noop["updated"]), (0, 0))
        # A label arriving later updates outcome only; probabilities remain identical.
        with closing(sqlite3.connect(self.gate)) as db:
            db.execute("UPDATE rounds SET official_outcome='up', settled_at=? WHERE start=?",
                       (T0 + 7805, T0 + 7500))
            db.commit()
        out = shadow.record(self.shadow, self.gate, freeze=FREEZE, now=2000)
        self.assertEqual(out["inserted"], 0)
        report = shadow.report(self.shadow, self.gate, FREEZE)
        self.assertEqual(report["stages"]["open"]["resolved"], 1)
        self.assertEqual(report["stages"]["middle"]["resolved"], 1)
        self.assertEqual(report["stages"]["open"]["pending"], 1)
        with closing(sqlite3.connect(self.shadow)) as db:
            after = db.execute("SELECT * FROM shadow WHERE stage='open' AND start=?",
                               (T0 + 7500,)).fetchone()
            pending = db.execute("SELECT actual FROM shadow WHERE stage='open' AND start=?",
                                 (T0 + 7800,)).fetchone()
        self.assertEqual(after[4:7], first[4:7])
        self.assertEqual(after[7], "up")
        self.assertIsNone(pending[0])
        self.assertAlmostEqual(report["stages"]["open"]["market_twap_brier"],
                               (after[6] - 1) ** 2, places=5)

    def test_old_shadow_rows_get_quote_snapshots_backfilled(self):
        shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1000)
        with closing(sqlite3.connect(self.shadow)) as db:
            db.execute("UPDATE shadow SET twap=NULL, up_payout=NULL, down_payout=NULL, up_available=NULL")
            db.commit()
        out = shadow.record(self.shadow, self.gate, freeze=FREEZE, now=2000)
        self.assertEqual((out["inserted"], out["updated"]), (0, 4))
        report = shadow.report(self.shadow, self.gate, FREEZE)
        self.assertEqual(report["stages"]["open"]["quote_snapshots"], 2)
        with closing(sqlite3.connect(self.shadow)) as db:
            row = db.execute("SELECT twap, up_payout, down_payout, up_available FROM shadow LIMIT 1").fetchone()
        self.assertTrue(all(value is not None for value in row))

    def test_no_future_labels_enter_frozen_training(self):
        result = shadow.load_or_create_meta(self.shadow, self.gate, FREEZE)
        self.assertEqual(result["freeze"], FREEZE)
        self.assertEqual(result["stages"]["open"]["training_samples"], 20)
        self.assertEqual(result["stages"]["middle"]["training_samples"], 20)
        self.assertLessEqual(result["stages"]["open"]["training_last_settled"], FREEZE)
        self.assertLessEqual(result["stages"]["middle"]["training_last_settled"], FREEZE)
        self.assertEqual(result["stages"]["open"]["training_last_settled"], T0 + 19 * 300 + 305)

    def test_freezes_are_not_mixed(self):
        shadow.load_or_create_meta(self.shadow, self.gate, FREEZE)
        with self.assertRaises(ValueError):
            shadow.load_or_create_meta(self.shadow, self.gate, FREEZE + 300)

    def test_gate_db_remains_read_only(self):
        shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1000)
        shadow.report(self.shadow, self.gate, FREEZE)
        self.assertEqual(self.before, hashlib.sha256(self.gate.read_bytes()).hexdigest())
        self.assertEqual(self.stat, self.gate.stat().st_mtime_ns)

    def test_report_text_and_schema(self):
        shadow.record(self.shadow, self.gate, freeze=FREEZE, now=1000)
        text = shadow.render_text(shadow.report(self.shadow, self.gate, FREEZE))
        self.assertIn("只记录，不交易", text)
        self.assertIn("已记录 4 条", text)
        self.assertIn("报价快照", text)
        with closing(sqlite3.connect(self.shadow)) as db:
            cols = {r[1] for r in db.execute("PRAGMA table_info(shadow)")}
        self.assertTrue({"market", "original", "market_twap", "actual",
                         "up_payout", "down_payout", "up_available"} <= cols)


if __name__ == "__main__":
    unittest.main()
