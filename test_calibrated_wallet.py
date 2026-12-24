import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .gate_price_calibration import Calibration, VERSION
from .gate_price_model import PriceModel
from .gate_paper import GatePaper, DUAL_POLICY
from .gate_samples import GateSamples
from .gate_shadow import Forecast, Shadow
from .gate_twap import GateHistory
from .test_gate_shadow import book
from .test_gate_walk_forward import sample


class CalibratedWalletTest(unittest.TestCase):
    def test_cutover_preserves_balance_and_accepts_only_next_valid_book(self):
        for case in ("pass", "expired", "missing", "zero_weight", "stale", "no_calibration", "worse", "gap"):
            with self.subTest(case=case), TemporaryDirectory() as folder:
                q = sample(0).quote
                history = GateHistory(Path(folder) / "gate.db")
                GateSamples(history)
                shadow = Shadow(history)
                shadow.model = Forecast(q.start, (1,))
                shadow.price_model = PriceModel(q.start, .001, (0, .4, 0, 0))
                if case != "no_calibration":
                    shadow.calibration = Calibration(q.start, 288, 180, 1., 0. if case == "zero_weight" else .5)
                paper = GatePaper(history, now=q.start-400, shadow=shadow)
                with closing(history.connect()) as db, db:
                    db.execute("UPDATE gate_paper_run SET entry_policy=?", (DUAL_POLICY,))
                    db.execute("""INSERT INTO gate_public_rounds(event_id,start,market_id,target,official_outcome,settled_at)
                        VALUES('0',?,'0','50000','Up',?)""", (q.start-300,q.start+5))
                    db.execute("""INSERT INTO gate_paper_entries(start,event_id,at,side,cost,topup,payout,probability,entry_policy)
                        VALUES(?,'0',?,'up','5','0','8.79',.6,?)""", (q.start-300,q.start-200,DUAL_POLICY))
                    db.execute("INSERT INTO gate_paper_wallet_transfers(at,amount,reason) VALUES(?,'3.79','settlement')",
                               (q.start+6,))
                    db.execute("INSERT INTO gate_public_rounds(event_id,start,market_id,target) VALUES('1',?,'1','50000')",
                               (q.start,))
                    db.executemany("""INSERT INTO gate_public_quotes(event_id,at,stage,twap,up_ask,down_ask)
                        VALUES('1',?,'middle','50400','.5','.5')""", [(t,) for t in range(q.at-70,q.at+16,5)])
                    db.execute("INSERT INTO gate_public_previews VALUES ('1',?,?)", (q.at-4,book(q.at-4)))
                    shadow.record(db, "1", replace(q, at=q.at-4), book(q.at-4), .8)
                paper.use_calibrated_policy(q.at-1)
                paper.use_calibrated_policy(q.at+5)
                state = paper.state(q.at)
                self.assertEqual((state["cash"],state["funds"],state["entries"]), (25,3.79,1))
                self.assertEqual(state["policy_since"], q.at-1)
                self.assertEqual(state["enabled_at"],q.start-400)
                with closing(history.connect()) as db, db, patch.object(paper, "forecast", return_value=(.2,.2)):
                    for delay in (0, 11 if case=="expired" else 4, 14):
                        t = q.at + delay
                        payload = book(q.at if case=="stale" else t, ".75" if case=="worse" and delay else ".5")
                        db.execute("INSERT INTO gate_public_previews VALUES ('1',?,?)", (t,payload))
                        if case=="gap" and not delay:
                            db.execute("INSERT INTO gate_public_previews VALUES ('1',?,?)", (t+2,book(t+2)))
                        if delay and case=="missing":
                            shadow.price_model = None
                        entered = paper.record(db,"1",replace(q,at=t),payload)
                        self.assertEqual(entered, case=="pass" and delay==4)
                state = paper.state(q.at+14)
                self.assertEqual(state["entry_policy"], VERSION)
                self.assertEqual(state["total_equity"], 28.79)
                self.assertEqual(state["entries"], 2 if case=="pass" else 1)
                self.assertEqual(state["recent"][-1]["entry_policy"],DUAL_POLICY)
                if case=="pass":
                    entry = state["recent"][0]
                    self.assertEqual((entry["cost"],entry["entry_policy"],entry["side"]), ("5",VERSION,"up"))
                    self.assertLess(entry["entry_probability"],entry["probability"])
