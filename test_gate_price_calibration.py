import json
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from . import gate_price_calibration as cal
from .gate_price_model import PriceModel
from .gate_samples import GateSamples
from .gate_shadow import Forecast, Shadow, VERSION, calibrated_entry, calibration_report
from .gate_twap import GateHistory
from .test_gate_shadow import book
from .test_gate_walk_forward import sample


class CalibrationTest(unittest.TestCase):
    def test_selection_bias_and_cutoff(self):
        h = [(i*300, i*300+305, i % 2 == 0, .75, .75, .5) for i in range(210)]
        before = h[200][1]
        self.assertIsNone(cal.fit_calibration(h, before-300))
        m = cal.fit_calibration(h, before)
        self.assertEqual(m, cal.fit_calibration(h[:200], before))
        self.assertEqual(m.edge_weight, 0)
        self.assertEqual(m.through, before-300)
        self.assertLess(m.direction(.75), .75)
        self.assertEqual(m.entry_confidence(.75, .5), .5)
        self.assertAlmostEqual(m.direction(.75), 1-m.direction(.25))
        self.assertIsNone(cal.fit_calibration([(*r[:4], None, None) for r in h], before))
        positive = [(*r[:2], i % 5 != 0, *r[3:]) for i, r in enumerate(h)]
        better = cal.fit_calibration(positive, before)
        self.assertGreater(better.edge_weight, .5)
        self.assertEqual(calibrated_entry(better, .75, .5, "up", book(100), "away", None)[1], "up")

    def test_confidence_never_increases_or_flips(self):
        m = cal.Calibration(0, 288, 180, 1.5, .1)
        for p, market in ((.51,.99), (.65,.15), (.25,.91), (.5,.9)):
            self.assertLessEqual(m.entry_confidence(p, market), max(p, 1-p))
            self.assertAlmostEqual(m.entry_confidence(p, market), m.entry_confidence(1-p, 1-market))
        for p, market, side in ((.65,.15,"up"), (.25,.91,"down"), (.8,.7,None)):
            self.assertIsNone(calibrated_entry(m, p, market, side, book(100), "away", None)[1])

    def test_live_only_uses_verified_settlements_and_deduplicates(self):
        q = sample(0).quote
        with TemporaryDirectory() as folder:
            history = GateHistory(Path(folder) / "gate.db")
            GateSamples(history)
            shadow = Shadow(history)
            shadow.model = Forecast(q.start, (1,))
            shadow.price_model = PriceModel(q.start, .001, (0, .4, 0, 0))
            shadow.calibration = cal.Calibration(q.start, 288, 150, 1., .5)
            seed = history.path.with_suffix(".price-seed.json")
            seed.write_text(json.dumps(dict(version=cal.PRICE_VERSION, rows=[
                dict(start=q.start, event_id="1", through=q.start-5, first=[q.at,.65], entry=None)])))
            with closing(history.connect()) as db, db:
                db.execute("""INSERT INTO gate_public_rounds
                    (event_id,start,market_id,target,official_outcome,settled_at)
                    VALUES('1',?,'1','50000','Up',?)""", (q.start,q.start+305))
                db.executemany("""INSERT INTO gate_public_quotes(event_id,at,stage,twap,up_ask,down_ask)
                                  VALUES('1',?,'middle','50400','.5','.5')""",
                               [(t,) for t in range(q.at-60, q.at, 5)])
                for t in (q.at, q.at+5):
                    db.execute("INSERT INTO gate_public_previews VALUES ('1',?,?)", (t, book(t)))
                    for _ in range(2):
                        shadow.record(db, "1", replace(q, at=t), book(t), .62)
                self.assertEqual(db.execute("SELECT count(*) FROM gate_price_adjusted").fetchone()[0], 2)
                self.assertEqual(cal.training_history(db, seed, VERSION, q.start+310), [])
                self.assertEqual(calibration_report(db, q.start+310)["rounds"], 0)
                db.execute("UPDATE gate_public_rounds SET final_price_verified=1,settlement='50500'")
                self.assertEqual(cal.training_history(db, seed, VERSION, q.start+305), [])
                past = cal.training_history(db, seed, VERSION, q.start+306)
                self.assertEqual(len(past), 1)
                self.assertNotEqual(past[0][3], .65)
                self.assertEqual(calibration_report(db, q.start+304)["rounds"], 0)
                stats = calibration_report(db, q.start+306)
                self.assertEqual((stats["rounds"], stats["raw_candidates"], stats["adjusted_candidates"]), (1,1,1))
                self.assertEqual(stats["calibrated"][0]["net"], 5)
                self.assertFalse(stats["passed"])
