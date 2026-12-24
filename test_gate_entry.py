import json
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from . import gate_entry as entry, gate_entry_forward as fw, gate_entry_replay as replay
from . import gate_shadow as shadow
from .gate_paper import GatePaper, CALIBRATED_POLICY
from .gate_price_calibration import Calibration
from .gate_price_model import PriceModel
from .gate_samples import GateSamples
from .gate_twap import GateHistory
from .test_gate_shadow import book
from .test_gate_walk_forward import sample


class StageTests(unittest.TestCase):
    def test_stage_fit_uses_distinct_settled_events_and_first_aligned_per_slot(self):
        def obs(i):
            start = i * 300
            ticks = [
                (start + 60, 0.7, 0.4, "up"),
                (start + 63, 0.78, 0.6, "up"),
                (start + 64, 0.95, 0.8, "up"),
                (start + 120, 0.30, 0.4, "down"),
                (start + 239, 0.7, 0.6, None),
                (start + 240, 0.9, 0.7, "up"),
            ]
            return entry.observation(start, start + 310, i % 3 == 0, ticks)

        history = [obs(i) for i in range(201)]
        self.assertEqual(history[0][3], ((63, 0.78, 0.6), (120, 0.3, 0.4), None))
        self.assertIsNone(entry.fit(history * 2, history[199][1]))
        fitted = entry.fit(history, history[200][1])
        self.assertEqual(fitted, entry.fit(history[:-1], history[200][1]))
        self.assertEqual(fitted.stages[0].samples, 200)
        self.assertIsNone(fitted.at(60000, 60059))
        self.assertEqual(fitted.at(60000, 60060), fitted.stages[0])
        self.assertIsNone(fitted.at(60000, 60180))
        self.assertIsNone(fitted.at(60000, 60240))
        self.assertIsNone(fitted.at(59700, 59820))
        self.assertIsNone(entry.fit_stage([(0.7, 0.6, True)] * 100))

    def test_no_direction_flip_and_cap(self):
        stage = entry.Stage(100, 2.0, 1.0)
        self.assertEqual(entry.candidate(stage, 0.7, 0.65, "up", lambda *_: True), (0.7, "up"))
        self.assertEqual(entry.candidate(stage, 0.3, 0.35, "down", lambda *_: True), (0.7, "down"))
        self.assertEqual(entry.candidate(stage, 0.7, 0.35, "up", lambda *_: True), (None, None))
        self.assertIsNone(entry.candidate(stage, 0.7, 0.65, "up", lambda *_: False)[1])
        self.assertIsNone(entry.candidate(entry.Stage(100, -2.0, 0), 0.7, 0.6, "up", lambda *_: True)[1])

    def test_second_attempt_never_skips_a_book_or_takes_a_third(self):
        def confirm(times, allowed, bad=None):
            records = [dict(at=t, confidence=0.68, entry_side="up") for t in allowed]
            books = [(t, book(100 if bad == t else t)) for t in times]
            return entry.confirm(records, books, shadow.execution)[0]

        self.assertIsNone(confirm([100, 102, 104], [100, 104]))
        self.assertEqual(confirm([100, 102, 104, 106], [100, 104, 106])["at"], 106)
        self.assertIsNone(confirm([100, 102, 104, 106, 108, 110], [100, 104, 108, 110]))
        self.assertIsNone(confirm([100, 111], [100, 111]))
        self.assertIsNone(confirm([100, 104], [100, 104], 104))
        self.assertEqual(confirm([100, 104, 110, 114], [100, 104, 110, 114])["at"], 104)

    def test_profit_cannot_hide_increased_gross_loss_or_drawdown(self):
        a = {"trades": 10, "net": 1.0, "loss": 5.0, "drawdown": 5.0, "without_best": 1.0}
        b = dict(a, trades=40, net=12.0)
        base = dict(predicted=0.75, observed=0.61, brier=0.22)
        new = dict(predicted=0.62, observed=0.61, brier=0.2)
        for d in (0, 1, 10):
            base[d], new[d] = a.copy(), b.copy()
        result = dict(current=base, proposed=new, paired=80)
        self.assertTrue(all(replay.checks(result).values()))
        for d, key, value in [
            (0, "loss", 10),
            (0, "drawdown", 10),
            (1, "loss", 10),
            (10, "net", -1),
            (0, "trades", 39),
        ]:
            prior = new[d][key]
            new[d][key] = value
            self.assertFalse(all(replay.checks(result).values()))
            new[d][key] = prior
        new["predicted"] = 0.9
        self.assertFalse(replay.checks(result)["probability_bias"])


class StrategyTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.history = GateHistory(Path(folder.name) / "gate.db")
        GateSamples(self.history)
        self.shadow = shadow.Shadow(self.history)
        self.q = sample(0).quote
        self.paper = GatePaper(self.history, now=self.q.start - 601, shadow=self.shadow)
        self.paper.use_calibrated_policy(self.q.start - 600)
        with closing(self.history.connect()) as db, db:
            fw.enroll(db, self.q.start - 1)
            fw.enroll(db, self.q.start + 700)
            self.assertEqual(
                db.execute("SELECT since FROM gate_stage_validation").fetchone()[0], self.q.start
            )

    def add_forward(self, db, i, lose=False):
        start = self.q.start + i * 300
        eid = str(i)
        outcome = "Down" if lose else "Up"
        db.execute(
            """INSERT INTO gate_public_rounds
            (event_id,start,market_id,target,settlement,official_outcome,settled_at,final_price_verified)
            VALUES(?,?,?,'50000',?,?,?,1)""",
            (eid, start, eid, "49999" if lose else "50100", outcome, start + 305),
        )
        for elapsed in (60, 64, 68, 74, 78):
            at = start + elapsed
            db.execute("INSERT INTO gate_public_previews VALUES (?,?,?)", (eid, at, book(at)))
            db.execute(
                "INSERT INTO gate_price_forecasts VALUES (?,?,?,?,?,.75,'up')",
                (entry.PRICE_VERSION, eid, start, at, start),
            )
            db.execute(
                "INSERT INTO gate_price_adjusted VALUES (?,?,?,?,?,288,150,1.,.1,.75,.5,NULL)",
                (CALIBRATED_POLICY, eid, start, at, start),
            )
            db.execute(
                "INSERT INTO gate_stage_forecasts VALUES (?,?,?,?,?,120,1.,.5,.70,?)",
                (entry.VERSION, eid, start, at, start, "up" if i % 10 == 0 else None),
            )

    def test_no_switch_if_incomplete_unverified_or_before_cutoff(self):
        with closing(self.history.connect()) as db, db:
            self.add_forward(db, 0)
            now = self.q.start + 305
            self.assertFalse(list(fw.ledger(db, self.q.start, now - 1)))
            self.assertTrue(list(fw.ledger(db, self.q.start, now))[0][0]["complete"])
            db.execute("DELETE FROM gate_stage_forecasts WHERE at=?", (self.q.start + 60,))
            self.assertFalse(list(fw.ledger(db, self.q.start, now))[0][0]["complete"])
            db.execute("UPDATE gate_public_rounds SET final_price_verified=0")
            self.assertFalse(list(fw.ledger(db, self.q.start, now)))
        fw.process(self.history, now)
        self.assertEqual(self.paper.state(now)["entry_policy"], CALIBRATED_POLICY)

    def test_switch_once_if_passed_preserve_accounts_on_restart(self):
        now = self.q.start + 400 * 300 + 30
        with closing(self.history.connect()) as db, db:
            for i in range(400):
                self.add_forward(db, i)
            db.execute(
                """INSERT INTO gate_paper_entries
                (start,event_id,at,side,cost,topup,payout,probability,entry_policy)
                VALUES(?,'0',?,'up','5','0','8.79',.7,?)""",
                (self.q.start, self.q.at, CALIBRATED_POLICY),
            )
            db.execute(
                "INSERT INTO gate_paper_wallet_transfers(at,amount,reason) VALUES(?,'3.79','settlement')",
                (self.q.start + 310,),
            )
        with patch("time.time", return_value=now):
            fw.process(self.history, now)
            fw.process(self.history, now + 300)
        self.paper.use_calibrated_policy(now + 600)
        state = self.paper.state(now + 600)
        self.assertEqual((state["cash"], state["funds"], state["entries"]), (25.0, 3.79, 1))
        self.assertEqual((state["entry_policy"], state["policy_since"]), (entry.VERSION, now))
        self.assertEqual(state["policy_entries"], 0)
        with closing(self.history.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM gate_paper_policy_changes").fetchone()[0], 2)

    def test_failed_validation_cannot_reroll(self):
        now = self.q.start + 400 * 300 + 30
        with closing(self.history.connect()) as db, db:
            for i in range(400):
                self.add_forward(db, i, lose=i == 0)
        fw.process(self.history, now)
        with closing(self.history.connect()) as db, db:
            row = db.execute("SELECT passed,report FROM gate_stage_validation").fetchone()
            self.assertEqual(row[0], 0)
            self.assertFalse(json.loads(row[1])["checks"]["no_extra_loss"])
            db.execute("UPDATE gate_public_rounds SET official_outcome='Up',settlement='50100'")
        fw.process(self.history, now + 300)
        self.assertEqual(self.paper.state(now + 300)["entry_policy"], CALIBRATED_POLICY)

    def test_new_wallet_only_after_cutover_and_two_fresh_quotes(self):
        q = self.q
        a = self.shadow
        a.model = shadow.Forecast(q.start, (0,))
        a.price_model = PriceModel(q.start, 0.001, (0, 0.4, 0, 0))
        a.calibration = Calibration(q.start, 288, 150, 1.0, 0.3)
        a.stage_calibration = entry.Calibration(q.start, (entry.Stage(200, 1.0, 1.0),) * 3)
        with closing(self.history.connect()) as db, db, patch.object(
            self.paper, "forecast", return_value=(0.7, 0.7)
        ):
            db.execute("UPDATE gate_paper_run SET entry_policy=?", (entry.VERSION,))
            db.execute(
                "INSERT INTO gate_paper_policy_changes(changed_at,previous,policy) VALUES(?,?,?)",
                (q.start - 5, CALIBRATED_POLICY, entry.VERSION),
            )
            db.execute(
                "INSERT INTO gate_public_rounds(event_id,start,market_id,target) VALUES('e',?,'m','50000')",
                (q.start,),
            )
            db.executemany(
                """INSERT INTO gate_public_quotes(event_id,at,stage,twap,up_ask,down_ask)
                              VALUES ('e',?,'middle','50400','.55','.46')""",
                [(t,) for t in range(q.at - 60, q.at + 16, 5)],
            )
            for elapsed in (0, 4, 8, 12):
                t = q.at + elapsed
                preview = book(t, ".55")
                db.execute("INSERT INTO gate_public_previews VALUES('e',?,?)", (t, preview))
                event = replace(q, at=t, down_payout=shadow.Decimal(12))
                self.assertEqual(self.paper.record(db, "e", event, preview), elapsed == 4)
        state = self.paper.state(q.at + 20)
        self.assertEqual((state["cash"], state["pending"], state["entries"]), (20.0, 1, 1))
        self.assertEqual(state["recent"][0]["entry_policy"], entry.VERSION)
